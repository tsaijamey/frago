/**
 * 左栏两个筛选维度的取数逻辑：搜索、时间范围、状态各管各的，计数在状态之前算完。
 *
 * 时间范围比的是**排序用的那个时刻**（最后一句回复，取不到才退回文件动过的时刻），
 * 不是创建时刻——一场半年前开、昨天还在跑的会话，问「最近七天」时必须留下。所以样本
 * 的时刻按取数那一刻现算，不写死。
 *
 * 搜索有两条腿：本地筛标题目录编号，服务端搜会话内容，结果取并集。
 */

import { act, renderHook, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import {
  activityTs,
  useWorkbenchSessions,
  withinToday,
  type WorkbenchSession,
} from '../useWorkbenchSessions';

const DAY = 24 * 60 * 60 * 1000;

function session(over: Partial<WorkbenchSession> & Pick<WorkbenchSession, 'session_id'>): WorkbenchSession {
  const now = Date.now();
  return {
    family: 'claude-code',
    title: '会话工作台 webUI',
    directory: '/Users/frago/Repos/frago',
    created_at: now - 200 * DAY,
    last_active_at: now,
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

function fixture(): WorkbenchSession[] {
  const now = Date.now();
  return [
    session({ session_id: 'today', title: '今天说过话', last_reply_at: now - 2 * 60_000 }),
    session({
      session_id: 'three-days',
      title: '三天前说过话',
      last_reply_at: now - 3 * DAY,
      status: 'error',
    }),
    session({
      session_id: 'old',
      title: '半年前就没动了',
      created_at: now - 200 * DAY,
      last_reply_at: null,
      status: 'idle',
      family: 'opencode',
    }),
  ];
}

beforeEach(() => {
  vi.stubGlobal(
    'fetch',
    vi.fn(async () => ({ ok: true, json: async () => fixture() })) as unknown as typeof fetch
  );
});

afterEach(() => {
  vi.unstubAllGlobals();
});

async function loaded() {
  const hook = renderHook(() => useWorkbenchSessions());
  await waitFor(() => expect(hook.result.current.sessions).toHaveLength(3));
  return hook.result;
}

describe('useWorkbenchSessions', () => {
  it('默认只摆今天，档位是全部', async () => {
    const result = await loaded();
    expect(result.current.filter).toBe('all');
    expect(result.current.visible.map((s) => s.session_id)).toEqual(['today']);
    expect(result.current.counts.all).toBe(1);
  });

  it('人从 timeline 捡回来的旧会话也进来，计数跟着一起算', async () => {
    const picked = new Set(['old']);
    const hook = renderHook(() => useWorkbenchSessions(() => false, picked));
    await waitFor(() => expect(hook.result.current.sessions).toHaveLength(3));
    expect(hook.result.current.visible.map((s) => s.session_id)).toEqual(['today', 'old']);
    expect(hook.result.current.counts.all).toBe(2);
  });

  it('同一编号只留一行：opencode 的重复副本不摆两张卡', async () => {
    const now = Date.now();
    const dup = session({ session_id: 'dup', last_reply_at: now - 60_000 });
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => ({
        ok: true,
        json: async () => [dup, { ...dup, title: '加工副本' }],
      })) as unknown as typeof fetch
    );
    const hook = renderHook(() => useWorkbenchSessions());
    await waitFor(() => expect(hook.result.current.sessions).toHaveLength(1));
    expect(hook.result.current.sessions[0].title).toBe(dup.title);
    expect(hook.result.current.visible).toHaveLength(1);
  });

  it('For you 档只留判定为 For you 的那几场，计数在档位之前算完', async () => {
    // 判定由页面交进来（它来自终端，不在这份清单里）。three-days 是旧会话，靠「捡回来」
    // 留在今天，才轮得到档位去筛它。
    const picked = new Set(['three-days']);
    const hook = renderHook(
      () => useWorkbenchSessions((id) => id === 'three-days', picked)
    );
    await waitFor(() => expect(hook.result.current.sessions).toHaveLength(3));
    const result = hook.result;

    act(() => result.current.setFilter('for-you'));
    expect(result.current.visible.map((s) => s.session_id)).toEqual(['three-days']);
    expect(result.current.counts.all).toBe(2);
    expect(result.current.counts['for-you']).toBe(1);
  });
});

describe('切去别的菜单再回来', () => {
  afterEach(() => {
    delete (window as unknown as { __frago_prefetched__?: unknown }).__frago_prefetched__;
  });

  it('不再拿网页刚打开时预取的那份旧清单，接着显示上次的清单并立刻重取', async () => {
    // 网页刚打开时预取到的清单里还没有后来新开的那一场。
    const stale = [session({ session_id: 'today' })];
    (window as unknown as { __frago_prefetched__: unknown }).__frago_prefetched__ = {
      sessions: stale,
      fetchedAt: Date.now(),
    };
    const fresh = [session({ session_id: 'today' }), session({ session_id: 'new-one' })];
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => ({ ok: true, json: async () => fresh })) as unknown as typeof fetch
    );

    const first = renderHook(() => useWorkbenchSessions());
    await waitFor(() => expect(first.result.current.sessions).toHaveLength(1));
    // 开局那一份用掉之后，定时重取把新开的那一场带回来。
    await act(async () => {
      await first.result.current.reload();
    });
    expect(first.result.current.sessions).toHaveLength(2);
    first.unmount();

    const second = renderHook(() => useWorkbenchSessions());
    // 一挂回来就是上次那份，没有退回预取的旧清单。
    expect(second.result.current.sessions.map((s) => s.session_id)).toEqual(['today', 'new-one']);
    await waitFor(() => expect(fetch).toHaveBeenCalledTimes(2));
    expect(second.result.current.sessions).toHaveLength(2);
  });
});

describe('排序与筛选用的时刻', () => {
  it('有回复时刻就用它，NEVER 用文件动过的时刻', () => {
    const now = Date.now();
    const s = session({
      session_id: 'x',
      last_active_at: now,
      last_reply_at: now - 10 * DAY,
    });
    expect(activityTs(s)).toBe(now - 10 * DAY);
  });

  it('取不到回复时刻才退回文件动过的时刻', () => {
    const now = Date.now();
    expect(activityTs(session({ session_id: 'x', last_active_at: now }))).toBe(now);
  });

  it('只被 hook 蹭过的老会话今天不留：判的是最后一句回复，不是文件时刻', async () => {
    const now = Date.now();
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => ({
        ok: true,
        json: async () => [
          // 文件是刚刚动过的（hook 写了一条），但最后一句回复是二十天前。
          session({
            session_id: 'touched-only',
            last_active_at: now - 60_000,
            last_reply_at: now - 20 * DAY,
          }),
          session({ session_id: 'really-talked', last_reply_at: now - 60_000 }),
        ],
      })) as unknown as typeof fetch
    );
    const hook = renderHook(() => useWorkbenchSessions());
    await waitFor(() => expect(hook.result.current.sessions).toHaveLength(2));

    act(() => hook.result.current.setFilter('all'));

    expect(hook.result.current.visible.map((s) => s.session_id)).toEqual(['really-talked']);
  });
});

describe('预取在途复用与按需全量历史', () => {
  afterEach(() => {
    delete (window as unknown as { __frago_prefetched__?: unknown }).__frago_prefetched__;
  });

  it('HTML 预取请求仍在途中时直接复用同一个 Promise，不发出第二次重复 fetch', async () => {
    const now = Date.now();
    const recent = [session({ session_id: 'today-only', last_reply_at: now - 30_000 })];
    let resolvePrefetch!: (val: { sessions: WorkbenchSession[]; totalCount: number }) => void;
    const inflight = new Promise<{ sessions: WorkbenchSession[]; totalCount: number }>((res) => {
      resolvePrefetch = res;
    });
    (window as unknown as { __frago_prefetched__: unknown }).__frago_prefetched__ = {
      sessions: null,
      totalCount: null,
      fetchedAt: null,
      windowHours: 24,
      promise: inflight,
    };
    const fetchSpy = vi.fn(async () => ({ ok: true, json: async () => fixture() }));
    vi.stubGlobal('fetch', fetchSpy as unknown as typeof fetch);

    const hook = renderHook(() => useWorkbenchSessions());
    await act(async () => {
      resolvePrefetch({ sessions: recent, totalCount: 5495 });
      await inflight;
    });
    await waitFor(() => expect(hook.result.current.sessions).toHaveLength(1));
    expect(hook.result.current.totalCount).toBe(5495);
    expect(fetchSpy).not.toHaveBeenCalled();
  });

  it('调用 loadFullHistory 时请求全量接口并更新 hasFullHistory', async () => {
    const urls: string[] = [];
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL) => {
        urls.push(String(input));
        return {
          ok: true,
          headers: new Headers({ 'X-Frago-Total-Sessions': '5495' }),
          json: async () => fixture(),
        };
      }) as unknown as typeof fetch
    );

    const hook = renderHook(() => useWorkbenchSessions());
    await waitFor(() => expect(hook.result.current.sessions).toHaveLength(3));
    expect(urls[0]).toContain('window_hours=24');
    expect(hook.result.current.totalCount).toBe(5495);
    expect(hook.result.current.hasFullHistory).toBe(false);

    await act(async () => {
      await hook.result.current.loadFullHistory?.();
    });
    expect(urls[1]).toBe('/api/workbench/sessions');
    expect(hook.result.current.hasFullHistory).toBe(true);
  });

  it('全量历史加载后再合并 24h 窗口数据时，保持按 created_at 倒序，不按最后活动时间跳动', async () => {
    const now = Date.now();
    const newerCreated = session({
      session_id: 'newer-created',
      created_at: now - 10_000,
      last_active_at: now - 10_000,
      last_reply_at: now - 10_000,
    });
    const olderCreated = session({
      session_id: 'older-created',
      created_at: now - 100_000,
      last_active_at: now - 90_000,
      last_reply_at: now - 90_000,
    });
    const olderWithNewReply = session({
      session_id: 'older-created',
      created_at: now - 100_000,
      last_active_at: now - 1_000,
      last_reply_at: now - 1_000,
    });
    const ancientHistory = session({
      session_id: 'ancient-history',
      created_at: now - 5 * 24 * 3600_000,
      last_active_at: now - 5 * 24 * 3600_000,
      last_reply_at: now - 5 * 24 * 3600_000,
    });

    let call = 0;
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL) => {
        call += 1;
        const url = String(input);
        const body =
          call === 1
            ? [newerCreated, olderCreated]
            : url === '/api/workbench/sessions'
              ? [newerCreated, olderCreated, ancientHistory]
              : [newerCreated, olderWithNewReply];
        return {
          ok: true,
          headers: new Headers({ 'X-Frago-Total-Sessions': '3' }),
          json: async () => body,
        };
      }) as unknown as typeof fetch
    );

    const hook = renderHook(() => useWorkbenchSessions());
    await waitFor(() => expect(hook.result.current.sessions).toHaveLength(2));
    expect(hook.result.current.sessions.map((s) => s.session_id)).toEqual([
      'newer-created',
      'older-created',
    ]);

    await act(async () => {
      await hook.result.current.loadFullHistory?.();
    });
    expect(hook.result.current.sessions.map((s) => s.session_id)).toEqual([
      'newer-created',
      'older-created',
      'ancient-history',
    ]);

    // 模拟全量加载后的增量窗口轮询：older-created 有了最新回复，但按 created_at 仍须排在 newer-created 之后
    await act(async () => {
      await hook.result.current.reload();
    });
    expect(hook.result.current.sessions.map((s) => s.session_id)).toEqual([
      'newer-created',
      'older-created',
      'ancient-history',
    ]);
  });

  it('withinToday 为 24h 内被延迟回调唤醒的旧 worker 保留最小非平铺宿主锚点，不连带陈年兄弟', () => {
    const now = Date.now();
    const oldRoot = session({
      session_id: 'old-human-root',
      origin: 'human',
      created_at: now - 5 * DAY,
      last_active_at: now - 5 * DAY,
      last_reply_at: now - 5 * DAY,
    });
    const oldMiddleWorker = session({
      session_id: 'old-middle-worker',
      origin: 'worker',
      parent_session_id: 'old-human-root',
      host_session_id: 'old-human-root',
      created_at: now - 5 * DAY,
      last_active_at: now - 5 * DAY,
      last_reply_at: now - 5 * DAY,
    });
    const staleSibling = session({
      session_id: 'stale-sibling-worker',
      origin: 'worker',
      parent_session_id: 'old-human-root',
      host_session_id: 'old-human-root',
      created_at: now - 5 * DAY,
      last_active_at: now - 5 * DAY,
      last_reply_at: now - 5 * DAY,
    });
    const wokenWorker = session({
      session_id: 'woken-by-callback',
      origin: 'worker',
      parent_session_id: 'old-middle-worker',
      host_session_id: 'old-human-root',
      created_at: now - 5 * DAY,
      last_active_at: now - 60_000,
      last_reply_at: now - 60_000,
    });
    const kept = withinToday([oldRoot, oldMiddleWorker, staleSibling, wokenWorker], new Set(), now);
    expect(kept.map((s) => s.session_id)).toEqual(['old-human-root', 'woken-by-callback']);
  });

  it('在途轮询请求晚于 setSessionTitle 返回时不会将新标题滑回旧值', async () => {
    const now = Date.now();
    const staleRow = session({
      session_id: 's-race',
      title: '旧标题',
      created_at: now - 10_000,
      last_active_at: now - 5_000,
    });
    const freshRow = session({
      session_id: 's-race',
      title: '服务端最新标题',
      custom_title: '服务端最新标题',
      created_at: now - 10_000,
      last_active_at: now - 1_000,
    });

    let resolveInFlight!: (value: Response) => void;
    let call = 0;
    vi.stubGlobal(
      'fetch',
      vi.fn(() => {
        call += 1;
        if (call === 1) {
          return Promise.resolve({
            ok: true,
            headers: new Headers({ 'X-Frago-Total-Sessions': '1' }),
            json: async () => [staleRow],
          });
        }
        if (call === 2) {
          return new Promise<Response>((resolve) => {
            resolveInFlight = resolve;
          });
        }
        return Promise.resolve({
          ok: true,
          headers: new Headers({ 'X-Frago-Total-Sessions': '1' }),
          json: async () => [freshRow],
        });
      }) as unknown as typeof fetch
    );

    const hook = renderHook(() => useWorkbenchSessions());
    await waitFor(() => expect(hook.result.current.sessions).toHaveLength(1));
    expect(hook.result.current.sessions[0].title).toBe('旧标题');

    // 第 2 次轮询先发出去，仍处于在途状态
    let reloadPromise!: Promise<void>;
    act(() => {
      reloadPromise = hook.result.current.reload();
    });

    // 轮询在途期间用户改名或星标生成，本地立刻写入新标题
    act(() => {
      hook.result.current.setSessionTitle?.('s-race', '刚改好的新标题');
    });
    expect(hook.result.current.sessions[0].title).toBe('刚改好的新标题');

    // 早先发出的第 2 次轮询此时带着旧标题返回，不应把新标题盖回旧值
    await act(async () => {
      resolveInFlight({
        ok: true,
        headers: new Headers({ 'X-Frago-Total-Sessions': '1' }),
        json: async () => [staleRow],
      } as unknown as Response);
      await reloadPromise;
    });
    expect(hook.result.current.sessions[0].title).toBe('刚改好的新标题');

    // 后续新发起的第 3 次轮询返回服务端最新标题时，正常采纳
    await act(async () => {
      await hook.result.current.reload();
    });
    expect(hook.result.current.sessions[0].title).toBe('服务端最新标题');
  });
});
