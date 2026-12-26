/**
 * 事项 B（PM-SPEC-20261225-SESSION-AVATAR-CHANNEL-FOLD）全场景回归单测：
 * - 底部「消息通道」默认折叠区（含主行计数、待拍板/运行中微提醒、无渠道时整块隐藏）；
 * - 按 `channel_conv_key` 聚合最新代顶格加粗主行 + 次行「前序 N ▸」抽屉（点击不误选、#4→#1 倒序、悬停中文说明不露工程枚举）；
 * - 置顶优先提位与底部计数扣减；
 * - 三态筛选（「全部」只计主干、「等待拍板 / 待你处理」全量涵盖并直展命中渠道项）；
 * - 单员工筛选两段平铺（上方桌面主干 + 下方常展「消息通道」）；
 * - 选中历史换代时级联自动展开折叠区与前序抽屉，且不覆写用户本地折叠偏好。
 */

import { beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen } from '@testing-library/react';
import { TestRail, fakeForYou } from './railTestKit';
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
    created_at: NOW - 30 * 60_000,
    last_active_at: NOW - 10 * 60_000,
    last_reply_at: NOW - 10 * 60_000,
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

function makeSampleSessions(): WorkbenchSession[] {
  const stockConv = 'feishu:bot1:oc_stock';
  const paConv = 'feishu:bot2:oc_pa';
  return [
    makeSession('desk-plain-1', {
      title: '核实agy恢复会话参数',
      origin: 'human',
      created_at: NOW - 10 * 60_000,
      last_reply_at: NOW - 9 * 60_000,
    }),
    makeSession('desk-stock-1', {
      title: 'Monitor 518880 gold ETF',
      origin: 'web',
      employee_id: 'stock',
      employee_title: 'Stock专员',
      created_at: NOW - 20 * 60_000,
      last_reply_at: NOW - 3 * 60_000,
    }),
    // Stock 5 代飞书对话
    makeSession('stock-g5', {
      title: '◐ 默认池六指标选股复测',
      origin: 'channel',
      work_source: 'channel',
      channel_label: '飞书群',
      employee_id: 'stock',
      employee_title: 'Stock专员',
      parent_session_id: 'stock-g4',
      relation: { kind: 'handoff', closed: false },
      channel_conv_key: stockConv,
      channel_generation: 5,
      channel_rollover_kind: 'auto',
      channel_rollover_reason: 'context_watermark',
      created_at: NOW - 15 * 60_000,
      last_reply_at: NOW - 15 * 60_000,
    }),
    makeSession('stock-g4', {
      title: '✓ 双池38只六指标选股',
      origin: 'channel',
      work_source: 'channel',
      channel_label: '飞书群',
      employee_id: 'stock',
      employee_title: 'Stock专员',
      parent_session_id: 'stock-g3',
      relation: { kind: 'handoff', closed: false },
      channel_conv_key: stockConv,
      channel_generation: 4,
      channel_rollover_kind: 'auto',
      channel_rollover_reason: 'hard_context_tokens',
      created_at: NOW - 40 * 60_000,
      last_reply_at: NOW - 40 * 60_000,
    }),
    makeSession('stock-g3', {
      title: '✓ 模拟盘与信号系统修补交付',
      origin: 'channel',
      work_source: 'channel',
      channel_label: '飞书群',
      employee_id: 'stock',
      employee_title: 'Stock专员',
      parent_session_id: 'stock-g2',
      relation: { kind: 'handoff', closed: false },
      channel_conv_key: stockConv,
      channel_generation: 3,
      channel_rollover_kind: 'manual_new',
      channel_rollover_reason: 'manual_new',
      created_at: NOW - 60 * 60_000,
      last_reply_at: NOW - 60 * 60_000,
    }),
    makeSession('stock-g2', {
      title: '◐ 1225·盘后策略复盘与拍板',
      origin: 'channel',
      work_source: 'channel',
      channel_label: '飞书群',
      employee_id: 'stock',
      employee_title: 'Stock专员',
      parent_session_id: 'stock-g1',
      relation: { kind: 'handoff', closed: false },
      channel_conv_key: stockConv,
      channel_generation: 2,
      channel_rollover_kind: 'auto',
      channel_rollover_reason: 'hard_steps',
      created_at: NOW - 90 * 60_000,
      last_reply_at: NOW - 90 * 60_000,
    }),
    makeSession('stock-g1', {
      title: '● 1224·标普500基金盘中盯',
      origin: 'channel',
      work_source: 'channel',
      channel_label: '飞书群',
      employee_id: 'stock',
      employee_title: 'Stock专员',
      parent_session_id: null,
      relation: null,
      channel_conv_key: stockConv,
      channel_generation: 1,
      channel_rollover_kind: null,
      channel_rollover_reason: null,
      created_at: NOW - 120 * 60_000,
      last_reply_at: NOW - 120 * 60_000,
    }),
    // 大助理 2 代飞书对话（带等待拍板）
    makeSession('pa-g2', {
      title: '◐ WebUI2.0划选与提示条改版',
      origin: 'channel',
      work_source: 'channel',
      channel_label: '飞书群',
      employee_id: 'personal-assistant',
      employee_title: '大助理',
      parent_session_id: 'pa-g1',
      relation: { kind: 'handoff', closed: false },
      channel_conv_key: paConv,
      channel_generation: 2,
      channel_rollover_kind: 'auto',
      channel_rollover_reason: 'hard_steps',
      need_decision: true,
      created_at: NOW - 25 * 60_000,
      last_reply_at: NOW - 25 * 60_000,
    }),
    makeSession('pa-g1', {
      title: '◐ 飞书语音消息能力补齐',
      origin: 'channel',
      work_source: 'channel',
      channel_label: '飞书群',
      employee_id: 'personal-assistant',
      employee_title: '大助理',
      parent_session_id: null,
      relation: null,
      channel_conv_key: paConv,
      channel_generation: 1,
      created_at: NOW - 180 * 60_000,
      last_reply_at: NOW - 180 * 60_000,
    }),
  ];
}

beforeEach(() => {
  pins.pinned = [];
  pins.collapsed = false;
  try {
    localStorage.removeItem('frago.workbench.channelSectionOpen');
  } catch {
    // ignore
  }
});

describe('事项 B：消息通道底部独立折叠区与多代自动换代展示', () => {
  it('无渠道会话时整块不渲染；有渠道会话时默认折叠、显示外部对话主行数与待拍板微提醒，且顶部「全部」仅计主干', () => {
    const desktopOnly = makeSampleSessions().filter((s) => s.origin !== 'channel');
    const { rerender } = render(
      <TestRail state={makeRailState(desktopOnly)} selectedId={null} onSelect={() => {}} />
    );
    expect(screen.queryByTestId('rail-channel-group')).toBeNull();

    const all = makeSampleSessions();
    rerender(<TestRail state={makeRailState(all)} selectedId={null} onSelect={() => {}} />);

    // 顶部「全部」只计 2 条桌面主干；「等待拍板」全量含渠道里的 pa-g2（1 条）
    expect(screen.getByTestId('rail-filter-all').textContent).toContain('2');
    expect(screen.getByTestId('rail-filter-decision').textContent).toContain('1');

    // 默认收起：只见 2 条桌面主干 + 底部折叠头（计数 2、提醒 1 待拍板、悬停提示 7 段）
    expect(screen.getAllByTestId('session-item')).toHaveLength(2);
    const toggle = screen.getByTestId('rail-channel-toggle');
    expect(toggle.getAttribute('aria-expanded')).toBe('false');
    expect(toggle.getAttribute('title')).toContain('2 个外部对话');
    expect(toggle.getAttribute('title')).toContain('7 段会话');
    expect(screen.getByTestId('rail-channel-cnt').textContent).toBe('2');
    expect(screen.getByTestId('rail-ch-alert').textContent).toContain('1 待拍板');
  });

  it('展开折叠区显示最新代顶格主行；点击「前序 4 ▸」不误选当前行并按 #4→#1 倒序展开，不裸露工程枚举', () => {
    const onSelect = vi.fn();
    render(<TestRail state={makeRailState(makeSampleSessions())} selectedId={null} onSelect={onSelect} />);

    fireEvent.click(screen.getByTestId('rail-channel-toggle'));
    expect(screen.getByTestId('rail-channel-toggle').getAttribute('aria-expanded')).toBe('true');

    // 展开后可见 2 桌面 + 2 渠道最新代主行（stock-g5 与 pa-g2），历史代默认收起
    const beforeDrawer = screen.getAllByTestId('session-item');
    expect(beforeDrawer).toHaveLength(4);
    expect(beforeDrawer[2].textContent).toContain('默认池六指标选股复测');
    expect(beforeDrawer[2].getAttribute('data-channel-main')).toBe('true');
    expect(beforeDrawer[3].textContent).toContain('WebUI2.0划选与提示条改版');

    // 点击「前序 4 ▸」展开 Stock 历史换代抽屉，绝不触发行选中
    const prevBtn = screen.getByTestId('ch-gen-toggle-stock-g5');
    expect(prevBtn.textContent).toContain('前序 4');
    fireEvent.click(prevBtn);
    expect(onSelect).not.toHaveBeenCalled();

    const afterDrawer = screen.getAllByTestId('session-item');
    expect(afterDrawer).toHaveLength(8);
    // 验证倒序 #4 → #3（带「新开」标） → #2 → #1
    expect(afterDrawer[3].textContent).toContain('双池38只六指标选股');
    expect(afterDrawer[3].textContent).toContain('#4');
    expect(afterDrawer[3].getAttribute('data-channel-gen-child')).toBe('true');
    expect(afterDrawer[4].textContent).toContain('模拟盘与信号系统修补交付');
    expect(afterDrawer[4].textContent).toContain('#3');
    expect(afterDrawer[4].textContent).toContain('新开');
    expect(afterDrawer[5].textContent).toContain('1225·盘后策略复盘与拍板');
    expect(afterDrawer[5].textContent).toContain('#2');
    expect(afterDrawer[6].textContent).toContain('1224·标普500基金盘中盯');
    expect(afterDrawer[6].textContent).toContain('#1');

    // 悬停说明为自然中文，严禁裸露 context_watermark / hard_steps / hard_context_tokens
    const g4Title = afterDrawer[3].getAttribute('title') ?? '';
    expect(g4Title).toContain('上下文长度达上限自动换代');
    expect(g4Title).not.toMatch(/hard_context_tokens|context_watermark|hard_steps/);
    expect(document.body.textContent).not.toMatch(/hard_context_tokens|context_watermark|hard_steps/);
  });

  it('置顶渠道会话提至顶部置顶区并带来源芯片，底部折叠区同步扣减对话计数', () => {
    pins.pinned = ['pa-g2'];
    render(<TestRail state={makeRailState(makeSampleSessions())} selectedId={null} onSelect={() => {}} />);

    // 顶部「全部」计 2 桌面 + 1 置顶渠道 = 3；底部折叠区剩 Stock 1 个对话
    expect(screen.getByTestId('rail-filter-all').textContent).toContain('3');
    expect(screen.getByTestId('rail-channel-cnt').textContent).toBe('1');
    expect(screen.queryByTestId('rail-ch-alert')).toBeNull();

    const items = screen.getAllByTestId('session-item');
    expect(items[0].textContent).toContain('WebUI2.0划选与提示条改版');
    expect(screen.getByTestId('ch-src-chip-pa-g2').textContent).toBe('飞书群');
    expect(screen.getByTestId('ch-gen-toggle-pa-g2').textContent).toContain('前序 1');
  });

  it('切入「等待拍板」或「待你处理」筛选时，命中渠道会话直接展开呈现不锁在折叠头后', () => {
    render(
      <TestRail
        state={makeRailState(makeSampleSessions())}
        selectedId={null}
        onSelect={() => {}}
        forYou={fakeForYou({
          'stock-g5': { waitingSince: NOW - 2 * 60_000, words: '等确认', unseen: true },
        })}
      />
    );

    fireEvent.click(screen.getByTestId('rail-filter-decision'));
    expect(screen.queryByTestId('rail-channel-toggle')).toBeNull();
    const decItems = screen.getAllByTestId('session-item');
    expect(decItems).toHaveLength(1);
    expect(decItems[0].textContent).toContain('WebUI2.0划选与提示条改版');
    expect(screen.getByTestId('ch-src-chip-pa-g2')).toBeTruthy();

    fireEvent.click(screen.getByTestId('rail-filter-foryou'));
    const fyItems = screen.getAllByTestId('session-item');
    expect(fyItems).toHaveLength(1);
    expect(fyItems[0].textContent).toContain('默认池六指标选股复测');
  });

  it('按单员工筛选（Stock专员）呈上方桌面主干 + 下方常展「消息通道」两段平铺', () => {
    render(<TestRail state={makeRailState(makeSampleSessions())} selectedId={null} onSelect={() => {}} />);

    fireEvent.click(screen.getByTestId('emp-dot-stock'));
    expect(screen.getByTestId('emp-filter-pill').textContent).toContain('Stock专员');
    expect(screen.getByTestId('emp-filter-channel-group')).toBeTruthy();
    expect(screen.getByTestId('emp-filter-channel-cnt').textContent).toBe('1');

    const items = screen.getAllByTestId('session-item');
    expect(items).toHaveLength(2);
    expect(items[0].textContent).toContain('Monitor 518880 gold ETF');
    expect(items[1].textContent).toContain('默认池六指标选股复测');
    expect(screen.getByTestId('ch-gen-toggle-stock-g5')).toBeTruthy();
  });

  it('外部直达选中历史代 stock-g2 时级联展开折叠区与前序抽屉，切回桌面后恢复原有折叠偏好', () => {
    const rows = makeSampleSessions();
    const { rerender } = render(
      <TestRail state={makeRailState(rows)} selectedId="stock-g2" onSelect={() => {}} />
    );

    expect(screen.getByTestId('rail-channel-toggle').getAttribute('aria-expanded')).toBe('true');
    const selectedEl = screen
      .getAllByTestId('session-item')
      .find((el) => el.getAttribute('aria-current') === 'true')!;
    expect(selectedEl.textContent).toContain('1225·盘后策略复盘与拍板');
    // 临时自动展开绝不覆写本地折叠偏好
    expect(localStorage.getItem('frago.workbench.channelSectionOpen')).toBeNull();

    // 切回桌面会话后自动恢复收起
    rerender(<TestRail state={makeRailState(rows)} selectedId="desk-plain-1" onSelect={() => {}} />);
    expect(screen.getByTestId('rail-channel-toggle').getAttribute('aria-expanded')).toBe('false');
    expect(screen.getAllByTestId('session-item')).toHaveLength(2);
  });
});
