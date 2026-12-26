/**
 * 左栏只留一个标记「For you」之后的用例。
 *
 * 盯的是摆放与字样：每张卡两行（标题、状态行，不展示内容预览），For you 与其余同一结构；分区顺序
 * Pinned → Everything else，For you 只挂标记、不单独成区也不改位置；所有 For you 标签
 * 同一画法（品牌绿）；档位只剩 For you / All；状态词一个都不出现；可关终端那一行；开在
 * tmux 里的流光照旧（主人 09-24 定）；点开记一笔看过了、但不撤 For you；选中那张发出后
 * 原位不动、切走才归位（第五轮）。
 * 挂不挂的判据由 `useForYou.test.ts` 把关，这里直接给定判定结果。
 */

import { useState } from 'react';
import { beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, fireEvent, render, screen } from '@testing-library/react';
import { useSessionLedgerStore } from '@/stores/sessionLedgerStore';

import { TestRail, fakeForYou, fakeViews } from './railTestKit';
import { placeHeld, slotOf, type RailSections } from '../SessionRail';
import type { WorkbenchSession, WorkbenchSessionsState } from '@/hooks/useWorkbenchSessions';
import type { ForYouInfo } from '@/hooks/useForYou';
import i18n from '@/i18n';

beforeAll(async () => {
  await i18n.changeLanguage('en');
});

const pins = vi.hoisted(() => ({ pinned: [] as string[], collapsed: false }));

vi.mock('@/hooks/useSessionPins', () => ({
  useSessionPins: () => ({
    pinned: pins.pinned,
    isPinned: (id: string) => pins.pinned.includes(id),
    toggle: vi.fn(async () => {}),
    collapsed: pins.collapsed,
    setCollapsed: vi.fn(),
  }),
}));

vi.mock('@/api', () => ({ closeTmuxSessions: vi.fn(async () => ({ results: [], closed: 1, failed: 0 })) }));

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
const NOW = Date.now();

function session(id: string, over: Partial<WorkbenchSession> = {}): WorkbenchSession {
  return {
    session_id: id,
    family: 'claude-code',
    title: `title ${id}`,
    directory: '/Users/frago/Repos/frago',
    created_at: NOW - 3_600_000,
    last_active_at: NOW - 600_000,
    last_reply_at: NOW - 600_000,
    agent_paths: [],
    status: 'done',
    digest_done: 'did a thing',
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
    setFilter: NOOP,
    counts: { all: rows.length, 'for-you': 1 },
    reload: async () => {},
  };
}

function info(over: Partial<ForYouInfo> = {}): ForYouInfo {
  return { waitingSince: NOW - 44 * 60_000, words: 'Want me to log it?', unseen: false, ...over };
}

const rows = [session('a'), session('b'), session('c')];

beforeEach(() => {
  pins.pinned = [];
  pins.collapsed = false;
});

describe('For you 在清单上', () => {
  it('每张卡两行：单行标题与状态行，去掉内容预览行；菜单按钮放在标题行最右', () => {
    render(<TestRail state={railState(rows)} selectedId={null} onSelect={NOOP} forYou={fakeForYou({ b: info() })} />);
    const items = screen.getAllByTestId('session-item');
    for (const el of items) {
      expect(el.querySelector('[data-testid=session-title]')).toBeTruthy();
      expect(el.querySelector('[data-testid=session-preview]')).toBeNull();
      expect(el.querySelector('.si-r1 [data-testid=session-menu-button]')).toBeTruthy();
      expect(el.className).toContain('px-3');
      expect(el.className).toContain('pt-2');
      expect(el.className).toContain('pb-[7px]');
      expect(el.querySelector('[data-testid=session-status]')?.className).toContain('mt-[3px]');
    }
    const waiting = items.find((el) => el.getAttribute('data-for-you') === 'true')!;
    expect(waiting.querySelector('[data-testid=session-status]')?.textContent).toContain('For you');
    expect(waiting.textContent).not.toContain('Want me to log it?');
    const other = items.find((el) => !el.getAttribute('data-for-you'))!;
    expect(other.textContent).not.toContain('did a thing');
    expect(screen.getAllByTestId('rail-status-foryou')).toHaveLength(1);
    // 摘要、预览、来源胶囊都退场了
    expect(screen.queryByTestId('digest-done')).toBeNull();
    expect(items.some((el) => el.textContent?.includes('Claude Code'))).toBe(false);
  });

  it('平铺清单取消旧分区标题：置顶排最前，其余主干按创建时间原序不动（For you 不插队）', () => {
    pins.pinned = ['c'];
    render(<TestRail state={railState(rows)} selectedId={null} onSelect={NOOP} forYou={fakeForYou({ b: info() })} />);
    const titles = screen.getAllByTestId('session-item').map((el) => el.textContent ?? '');
    expect(titles[0]).toContain('title c');
    expect(titles[1]).toContain('title a');
    expect(titles[2]).toContain('title b');
    expect(screen.queryByTestId('pinned-header')).toBeNull();
    expect(screen.queryByTestId('rest-header')).toBeNull();
    expect(screen.queryByTestId('for-you-header')).toBeNull();
  });

  it('置顶的 For you 只挂标记并按置顶列表排在最前，平铺卡保留图钉图标', () => {
    pins.pinned = ['c'];
    render(
      <TestRail
        state={railState(rows)}
        selectedId={null}
        onSelect={NOOP}
        forYou={fakeForYou({ b: info(), c: info() })}
      />
    );
    const items = screen.getAllByTestId('session-item');
    expect(items[0].textContent).toContain('title c');
    expect(items[0].getAttribute('data-for-you')).toBe('true');
    expect(items[0].querySelector('[data-testid=session-pinned]')).toBeTruthy();
    expect(screen.queryByTestId('for-you-header')).toBeNull();
  });

  it('员工头像与 8.5px 挖孔状态点并存，For you 渲染灰点行内态且无过期 .si-emp-bar 色带', () => {
    const withEmp = [session('a'), session('b', { employee_id: 'demo', employee_title: '演示专员' }), session('c')];
    render(<TestRail state={railState(withEmp)} selectedId={null} onSelect={NOOP} forYou={fakeForYou({ b: info() })} />);
    const items = screen.getAllByTestId('session-item');
    const waiting = items.find((el) => el.getAttribute('data-for-you') === 'true')!;
    const other = items.find((el) => !el.getAttribute('data-for-you'))!;
    expect(waiting.querySelector('.si-emp-bar')).toBeNull();
    expect(waiting.querySelector('[data-testid=session-signal]')).toBeNull();
    const empAv = waiting.querySelector('[data-testid=emp-dot-demo]')!;
    expect(empAv.className).toContain('emp-av-rail');
    expect(empAv.getAttribute('aria-label')).toBe('演示专员');
    expect(waiting.querySelector('[data-testid=rail-status-foryou]')?.className).toContain('st-fy');
    const defaultAv = other.querySelector('[data-default-session-avatar="true"]')!;
    expect(defaultAv).toBeTruthy();
    expect(defaultAv.tagName).toBe('SPAN');
    expect(defaultAv.className).toContain('emp-av-rail');
    expect(defaultAv.querySelector('.sess-av-glyph')).toBeTruthy();
    expect(defaultAv.querySelector('[data-status-badge="completed"]')).toBeTruthy();
    expect(other.querySelector('.emp-av-spacer')).toBeNull();
  });

  it('主干固定按上游创建时间顺序：Waiting decision / Error / For you 与更新活跃时间都不重排列表', () => {
    const orderedRows = [
      session('newer-plain', {
        title: '较新建的普通会话',
        created_at: NOW - 10 * 60_000,
        last_reply_at: NOW - 10 * 60_000,
        last_active_at: NOW - 10 * 60_000,
        status: 'done',
      }),
      session('mid-error', {
        title: '中间创建的异常会话',
        created_at: NOW - 30 * 60_000,
        last_reply_at: NOW - 1 * 60_000,
        last_active_at: NOW - 1 * 60_000,
        status: 'error',
      }),
      session('older-decision', {
        title: '更早创建的待拍板会话',
        created_at: NOW - 60 * 60_000,
        last_reply_at: NOW - 5_000,
        last_active_at: NOW - 5_000,
        need_decision: true,
        status: 'done',
      }),
    ];
    render(
      <TestRail
        state={railState(orderedRows)}
        selectedId={null}
        onSelect={NOOP}
        forYou={fakeForYou({
          'older-decision': info({ waitingSince: NOW - 5_000 }),
        })}
      />
    );
    const titles = screen.getAllByTestId('session-item').map((el) => el.textContent ?? '');
    expect(titles[0]).toContain('较新建的普通会话');
    expect(titles[1]).toContain('中间创建的异常会话');
    expect(titles[2]).toContain('更早创建的待拍板会话');
  });

  it('所有 For you 标签同一灰点行内态（.st-fy + .fy-dot），没有绿字也没有橙色或悬停原因', () => {
    render(
      <TestRail
        state={railState(rows)}
        selectedId={null}
        onSelect={NOOP}
        forYou={fakeForYou({
          a: info({ words: 'Reply with one letter: A or B.' }),
          b: info({ words: 'Want me to log it?' }),
          c: info({ words: 'API Error: connection reset' }),
        })}
      />
    );
    const chips = screen.getAllByTestId('rail-status-foryou');
    expect(chips).toHaveLength(3);
    expect(new Set(chips.map((c) => c.className)).size).toBe(1);
    for (const c of chips) {
      expect(c.className).toContain('st-fy');
      expect(c.querySelector('.fy-dot')).toBeTruthy();
      expect(c.className).not.toContain('text-accent-primary');
      expect(c.className).not.toContain('warning');
      expect(c.getAttribute('title')).toBeNull();
      expect(c.hasAttribute('data-emphasis')).toBe(false);
    }
  });

  it('标题单行省略（truncate）、悬停看全文；时长只写时长，悬停仍说停在几点', () => {
    render(<TestRail state={railState(rows)} selectedId={null} onSelect={NOOP} forYou={fakeForYou({ a: info() })} />);
    const item = screen.getAllByTestId('session-item').find((el) => el.getAttribute('data-for-you'))!;
    const title = item.querySelector('[data-testid=session-title]')!;
    expect(title.className).toContain('truncate');
    expect(title.className).toContain('font-semibold');
    expect(title.getAttribute('title')).toBe('title a');
    const age = item.querySelector('[data-testid=session-age]')!;
    expect(age.textContent).toBe('44 min');
    expect(age.getAttribute('title')).toMatch(/^Stopped at .* has been waiting for you since$/);
  });

  it('清单上没有 Set aside / dismiss 这类手动移出', () => {
    render(<TestRail state={railState(rows)} selectedId={null} onSelect={NOOP} forYou={fakeForYou({ a: info() })} />);
    fireEvent.click(screen.getAllByTestId('session-menu-button')[0]);
    const text = (document.body.textContent ?? '').toLowerCase();
    expect(text).not.toContain('set aside');
    expect(text).not.toContain('dismiss');
  });

  it('点开一张 For you 不撤它：没有调 suppress，它仍挂着', () => {
    const forYou = fakeForYou({ b: info() });
    const { rerender } = render(<TestRail state={railState(rows)} selectedId={null} onSelect={NOOP} forYou={forYou} />);
    fireEvent.click(screen.getAllByTestId('session-item')[0]);
    rerender(<TestRail state={railState(rows)} selectedId="b" onSelect={NOOP} forYou={forYou} />);
    expect(forYou.suppress).not.toHaveBeenCalled();
    const b = screen.getAllByTestId('session-item').find((el) => el.textContent?.includes('title b'))!;
    expect(b.getAttribute('data-for-you')).toBe('true');
  });

  it('顶栏提供三态互斥筛选（All / Waiting decision / For you），极简卡片不画多余徽标', () => {
    const extraRows = [
      ...rows,
      session('p1', { origin: 'pair' as WorkbenchSession['origin'], status: 'running' }),
    ];
    render(<TestRail state={railState(extraRows)} selectedId={null} onSelect={NOOP} />);
    expect(screen.getByTestId('rail-filter-all')).toBeTruthy();
    expect(screen.getByTestId('rail-filter-decision').querySelector('.wd-dot, .rtf-dot.dec')).toBeTruthy();
    expect(screen.getByTestId('rail-filter-foryou').querySelector('.fy-dot, .rtf-dot.fy')).toBeTruthy();
    expect(screen.queryByTestId('list-filter-all')).toBeNull();
    expect(screen.queryByTestId('session-badges')).toBeNull();
    expect(screen.queryByTestId('session-origin')).toBeNull();
    expect(screen.getAllByTestId('session-lifecycle')).toHaveLength(1);
    expect(screen.getByTestId('session-lifecycle').textContent).toBe('Running');
  });

  it('受控父级 filter (useState) 下，全部 → 待你处理 → 等待拍板 → 待你处理 → 全部 双向切换稳定不弹回 (P1-1)', () => {
    const mixed = [
      session('dec', { need_decision: true, status: 'idle' }),
      session('fy', { need_decision: false, status: 'idle' }),
      session('plain', { need_decision: false, status: 'done' }),
    ];
    function ControlledRail() {
      const [filter, setFilter] = useState<WorkbenchSessionsState['filter']>('all');
      const state: WorkbenchSessionsState = {
        ...railState(mixed),
        filter,
        setFilter,
      };
      return (
        <TestRail
          state={state}
          selectedId={null}
          onSelect={NOOP}
          forYou={fakeForYou({ fy: info() })}
        />
      );
    }

    render(<ControlledRail />);
    const titles = () =>
      screen
        .getAllByTestId('session-item')
        .map((el) => el.querySelector('[data-testid=session-title]')?.textContent);

    expect(screen.getByTestId('rail-filter-all').getAttribute('aria-selected')).toBe('true');
    expect(titles()).toHaveLength(3);

    fireEvent.click(screen.getByTestId('rail-filter-foryou'));
    expect(screen.getByTestId('rail-filter-foryou').getAttribute('aria-selected')).toBe('true');
    expect(titles()).toEqual(['title fy']);

    fireEvent.click(screen.getByTestId('rail-filter-decision'));
    expect(screen.getByTestId('rail-filter-decision').getAttribute('aria-selected')).toBe('true');
    expect(screen.getByTestId('rail-filter-all').getAttribute('aria-selected')).toBe('false');
    expect(titles()).toEqual(['title dec']);

    fireEvent.click(screen.getByTestId('rail-filter-foryou'));
    expect(screen.getByTestId('rail-filter-foryou').getAttribute('aria-selected')).toBe('true');
    expect(titles()).toEqual(['title fy']);

    fireEvent.click(screen.getByTestId('rail-filter-all'));
    expect(screen.getByTestId('rail-filter-all').getAttribute('aria-selected')).toBe('true');
    expect(titles()).toHaveLength(3);
  });

  it('时间后面不写 ago', () => {
    render(<TestRail state={railState(rows)} selectedId={null} onSelect={NOOP} />);
    expect(document.body.textContent).not.toContain('ago');
  });

  it('本地刚发出的那一场挂 Sending', () => {
    render(<TestRail state={railState(rows)} selectedId="a" onSelect={NOOP} sendingId="a" />);
    const item = screen.getAllByTestId('session-item')[0];
    expect(item.textContent).toContain('Sending');
  });
});

describe('不瞬移：选中那张发出后原位不动，切走才归位', () => {
  const titles = () => screen.getAllByTestId('session-item').map((el) => el.querySelector('[data-testid=session-title]')?.textContent);

  it('发出之后留在原位、状态行 Agent on it；For you 只撤标记', () => {
    const holdRows = [
      session('a', { status: 'error' as WorkbenchSession['status'] }),
      session('b'),
      session('c', { last_active_at: NOW - 120_000, last_reply_at: NOW - 120_000 }),
    ];
    const before = fakeForYou({ b: info() });
    const { rerender } = render(
      <TestRail state={railState(holdRows)} selectedId="b" onSelect={NOOP} forYou={before} />
    );
    expect(titles()).toEqual(['title a', 'title b', 'title c']);

    // 发出那一刻：这一场离开 For you（suppress 之后判定里没有它了），页面交出 holdId
    const after = fakeForYou({});
    rerender(
      <TestRail state={railState(holdRows)} selectedId="b" onSelect={NOOP} forYou={after} holdId="b" busyId="b" />
    );
    expect(titles()).toEqual(['title a', 'title b', 'title c']);
    expect(screen.queryByTestId('for-you-header')).toBeNull();
    const b = screen.getAllByTestId('session-item').find((el) => el.textContent?.includes('title b'))!;
    expect(b.querySelector('[data-testid=agent-on-it-chip]')).toBeTruthy();
    expect(b.querySelector('[data-testid=rail-status-foryou]')).toBeNull();

    // 切到别的会话：离开 For you 与松开 holdId 后仍保持固定创建时间顺序，不按最近活跃重排乱跳
    rerender(<TestRail state={railState(holdRows)} selectedId="a" onSelect={NOOP} forYou={after} holdId={null} />);
    expect(titles()).toEqual(['title a', 'title b', 'title c']);
    expect(screen.queryByTestId('for-you-header')).toBeNull();
  });

  it('发出时还在路上：状态行 Sending，不写时长', () => {
    render(<TestRail state={railState(rows)} selectedId="a" onSelect={NOOP} sendingId="a" busyId="a" />);
    const item = screen.getAllByTestId('session-item')[0];
    expect(item.querySelector('[data-testid=sending-chip]')).toBeTruthy();
    expect(item.querySelector('[data-testid=session-age]')).toBeNull();
  });
});

describe('原位保留的纯函数', () => {
  const [a, b, c, d] = ['a', 'b', 'c', 'd'].map((id) => session(id));
  const sections: RailSections = { pinned: [], rest: [a, b, c, d] };

  it('slotOf 记下分区与序位；不在主干里返回 null', () => {
    expect(slotOf(sections, 'c')).toMatchObject({ section: 'rest', index: 2 });
    expect(slotOf(sections, 'd')).toMatchObject({ section: 'rest', index: 3 });
    expect(slotOf(sections, 'zz')).toBeNull();
  });

  it('placeHeld 把它从新位置拿出来、摆回当时那一格，其余相对次序不变', () => {
    const held = slotOf(sections, 'c')!;
    const moved: RailSections = { pinned: [], rest: [c, a, b, d] };
    const out = placeHeld(moved, held);
    expect(out.rest.map((s) => s.session_id)).toEqual(['a', 'b', 'c', 'd']);
  });

  it('一时找不到它（比如筛在 For you 档）照当时那一份摆回去', () => {
    const held = slotOf(sections, 'b')!;
    const out = placeHeld({ pinned: [], rest: [a, c, d] }, held);
    expect(out.rest.map((s) => s.session_id)).toEqual(['a', 'b', 'c', 'd']);
  });

  it('没有保留时原样返回', () => {
    expect(placeHeld(sections, null)).toBe(sections);
  });
});

describe('可关的终端入口已随 #2 顶栏收束退场', () => {
  const exited = {
    name: 'frago-agent-x',
    session_id: 'x',
    client_alive: false,
    awaiting_input: null,
    stop_reason: null,
    last_stop_at: new Date(NOW - 3_600_000).toISOString(),
    closing_text: '',
  };

  it('左栏不再渲染 closable-terminals 独立汇总条', () => {
    render(
      <TestRail
        state={railState(rows)}
        selectedId={null}
        onSelect={NOOP}
        forYou={fakeForYou({}, { closable: [exited] })}
      />
    );
    expect(screen.queryByTestId('closable-terminals')).toBeNull();
  });
});

describe('另外两个标记', () => {
  it('开在 tmux 里的那一场，卡外面长一圈流光', () => {
    const { container } = render(
      <TestRail state={railState([session('a', { in_tmux: true }), session('b')])} selectedId={null} onSelect={NOOP} />
    );
    const framed = container.querySelectorAll('[data-live-edge="border"]');
    expect(framed).toHaveLength(1);
    expect(framed[0].textContent).toContain('title a');
  });

  it('点开一场会话就记一笔「看过了」', () => {
    const views = fakeViews();
    const onSelect = vi.fn();
    render(<TestRail state={railState(rows)} selectedId={null} onSelect={onSelect} views={views} />);
    fireEvent.click(screen.getAllByTestId('session-item')[0]);
    expect(views.markViewed).toHaveBeenCalledWith('a');
    expect(onSelect).toHaveBeenCalledWith('a');
  });

  it('PM-RELEASE-20261221-ANSWERED-CARD-STATUS-1：1.0 左栏列表消费轻本体乐观态，点选卡片作答后立即切为 Running 并在失败后无条件回退', () => {
    useSessionLedgerStore.setState({ sessionsById: {} });
    const snapTs = NOW - 60_000;
    const waitingRow = session('dec-1', {
      status: 'done',
      lifecycle_state: 'awaiting_input',
      need_decision: true,
      last_active_at: snapTs,
      last_reply_at: snapTs,
    });
    render(<TestRail state={railState([waitingRow])} selectedId={null} onSelect={NOOP} />);

    expect(screen.getByTestId('session-lifecycle').getAttribute('data-lifecycle')).toBe('waiting');
    expect(screen.getByTestId('rail-filter-decision').textContent).toContain('1');

    const submitTs = Date.now();
    act(() => {
      useSessionLedgerStore.getState().addOptimisticIntent({
        clientIntentId: 'rail-dec-1',
        sessionId: 'dec-1',
        kind: 'decision_answer',
        text: '【answer】A',
        lifecycleState: 'in_flight',
        createdAt: submitTs,
        updatedAt: submitTs,
      });
    });

    expect(screen.getByTestId('session-lifecycle').getAttribute('data-lifecycle')).toBe('running');
    expect(screen.getByTestId('rail-filter-decision').textContent).toContain('0');

    act(() => {
      useSessionLedgerStore
        .getState()
        .transitionOptimisticIntent('dec-1', 'rail-dec-1', 'failed', {
          errorCode: 'server_unavailable',
          nowMs: submitTs + 100,
        });
    });

    expect(screen.getByTestId('session-lifecycle').getAttribute('data-lifecycle')).toBe('waiting');
    expect(screen.getByTestId('rail-filter-decision').textContent).toContain('1');
    useSessionLedgerStore.setState({ sessionsById: {} });
  });
});
