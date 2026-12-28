/**
 * `Bug-R8` 根因修复专项单元测试（`useTeamState` & `usePeerRecords`）：
 * 1. 页面失活（`isActivePage=false`）或标签不可见（`visibilityState='hidden'`）时暂停 15s 轮询，
 *    切回活跃/可见时补拉一次；
 * 2. 在途去重（in-flight dedup）：轮询定时器与 WS `TEAM_PEER_ACTIVITY` 唤醒绝不叠加并发请求；
 * 3. `AbortController` 切码竞态防护：切换协助码时中止上一场在途请求并丢弃过期返回，零跨会话污染；
 * 4. 失效码熔断停轮询：命中后端 `relay_health === 'expired_or_invalid'` 或 404 `bad_code` 后
 *    立即标记 `expiredOrInvalid=true` 并停止所有后续自动轮询与 WS 触发（快进数分钟零新增请求）。
 */

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, renderHook } from '@testing-library/react';
import { MessageType } from '@/api/websocket';
import { PEER_POLL_MS, usePeerRecords, useTeamState } from '@/hooks/useTeam';

let wsHandler: ((msg: { type: string; data?: unknown }) => void) | null = null;

vi.mock('@/api/websocket', () => ({
  MessageType: { TEAM_PEER_ACTIVITY: 'team_peer_activity' },
  getWebSocketClient: () => ({
    on: (type: string, cb: (msg: { type: string; data?: unknown }) => void) => {
      if (type === 'team_peer_activity') wsHandler = cb;
      return () => {
        if (wsHandler === cb) wsHandler = null;
      };
    },
  }),
}));

function setVisibility(state: 'visible' | 'hidden') {
  Object.defineProperty(document, 'visibilityState', {
    configurable: true,
    value: state,
  });
  document.dispatchEvent(new Event('visibilitychange'));
}

function jsonRes(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });
}

beforeEach(() => {
  vi.useFakeTimers();
  wsHandler = null;
  setVisibility('visible');
});

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
  vi.clearAllMocks();
});

describe('Bug-R8 根因修复验证：useTeamState & usePeerRecords', () => {
  it('页面失活或标签隐藏时自动暂停 15s 轮询，恢复活跃可见后补拉一次', async () => {
    const fetchMock = vi.fn(async (_input: RequestInfo | URL) =>
      jsonRes({
        member: 'me',
        configured: true,
        relay_url: 'https://www.frago.ai',
        prefix: '',
        interval_seconds: 15,
        assists: [],
      })
    );
    vi.stubGlobal('fetch', fetchMock);

    const { rerender } = renderHook(({ active }) => useTeamState({ isActivePage: active }), {
      initialProps: { active: false },
    });

    await act(async () => {
      vi.advanceTimersByTime(PEER_POLL_MS * 3);
    });
    expect(fetchMock).toHaveBeenCalledTimes(0);

    // 切入活跃页 -> 立即拉取 1 次
    rerender({ active: true });
    await act(async () => {
      await Promise.resolve();
    });
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(String(fetchMock.mock.calls[0][0])).toBe('/api/assist');

    // 标签切到后台隐藏 -> 推进 3 个周期零新增请求
    setVisibility('hidden');
    await act(async () => {
      vi.advanceTimersByTime(PEER_POLL_MS * 3);
    });
    expect(fetchMock).toHaveBeenCalledTimes(1);

    // 标签重新可见 -> 立即补拉 1 次
    await act(async () => {
      setVisibility('visible');
      await Promise.resolve();
    });
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it('在途去重：上一个请求未返回时，轮询周期与 WS TEAM_PEER_ACTIVITY 不叠发并发请求', async () => {
    let resolveFirst!: (val: Response) => void;
    let callCount = 0;
    const fetchMock = vi.fn((input: RequestInfo | URL) => {
      callCount += 1;
      const url = String(input);
      if (url.includes('/records') && callCount === 1) {
        return new Promise<Response>((resolve) => {
          resolveFirst = resolve;
        });
      }
      return Promise.resolve(
        url.includes('/status')
          ? jsonRes({ exists: true, side: 'B', peer_present: true, inbox: 0, peer_inbox: 0 })
          : jsonRes({ records: [] })
      );
    });
    vi.stubGlobal('fetch', fetchMock);

    renderHook(() => usePeerRecords('CODE111111', { isActivePage: true }));
    await act(async () => {
      await Promise.resolve();
    });
    // 首轮并发拉 /records + /status 共 2 次
    expect(fetchMock).toHaveBeenCalledTimes(2);

    // 首轮仍在途时触发 2 次定时周期 + 1 次 WS 唤醒 -> 零新增并发请求
    await act(async () => {
      vi.advanceTimersByTime(PEER_POLL_MS * 2);
      wsHandler?.({ type: MessageType.TEAM_PEER_ACTIVITY, data: { code: 'CODE111111' } });
      await Promise.resolve();
    });
    expect(fetchMock).toHaveBeenCalledTimes(2);

    // 放行首轮
    await act(async () => {
      resolveFirst(jsonRes({ records: [] }));
      await Promise.resolve();
    });
  });

  it('切码竞态防护：切换协助码时立即 abort 旧请求并丢弃过期响应，绝不串流', async () => {
    const signals: AbortSignal[] = [];
    let resolveOldRecords!: (val: Response) => void;
    const fetchMock = vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
      if (init?.signal) signals.push(init.signal);
      const url = String(input);
      if (url.includes('OLD1111111/records')) {
        return new Promise<Response>((resolve) => {
          resolveOldRecords = resolve;
        });
      }
      if (url.includes('NEW2222222/records')) {
        return Promise.resolve(
          jsonRes({
            records: [
              {
                id: 'rec-new',
                session_id: 's-new',
                group_id: null,
                seq: 1,
                ts: 2000,
                kind: 'user.say',
                agent_path: [],
                payload: { text: '来自新协助码的消息' },
                raw_available: false,
              },
            ],
          })
        );
      }
      return Promise.resolve(
        jsonRes({ exists: true, side: 'B', peer_present: true, inbox: 0, peer_inbox: 0 })
      );
    });
    vi.stubGlobal('fetch', fetchMock);

    const { result, rerender } = renderHook(({ code }) => usePeerRecords(code), {
      initialProps: { code: 'OLD1111111' },
    });

    await act(async () => {
      await Promise.resolve();
    });
    expect(signals.length).toBeGreaterThanOrEqual(1);
    const oldSignal = signals[0];
    expect(oldSignal.aborted).toBe(false);

    // 立即切到 NEW2222222 -> 旧请求被 abort
    rerender({ code: 'NEW2222222' });
    expect(oldSignal.aborted).toBe(true);

    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(result.current.records).toHaveLength(1);
    expect(result.current.records[0].id).toBe('rec-new');

    // 即使旧响应迟到返回，也绝不能污染新码状态
    await act(async () => {
      resolveOldRecords(
        jsonRes({
          records: [
            {
              id: 'rec-stale-old',
              session_id: 's-old',
              group_id: null,
              seq: 1,
              ts: 1000,
              kind: 'user.say',
              agent_path: [],
              payload: { text: '过期串流' },
              raw_available: false,
            },
          ],
        })
      );
      await Promise.resolve();
    });
    expect(result.current.records).toHaveLength(1);
    expect(result.current.records[0].id).toBe('rec-new');
  });

  it('失效码熔断：后端 relayHealth=expired_or_invalid 时一次请求都不发；命中 404 bad_code 后立即停轮询', async () => {
    const fetchMock = vi.fn(async () =>
      jsonRes({ detail: { detail: '协助码已失效', trouble: 'bad_code' } }, 404)
    );
    vi.stubGlobal('fetch', fetchMock);

    // 情况 A：后端已标记 expired_or_invalid -> 零请求
    const { result: preExpired } = renderHook(() =>
      usePeerRecords('EXP0000000', { isActivePage: true, relayHealth: 'expired_or_invalid' })
    );
    await act(async () => {
      vi.advanceTimersByTime(PEER_POLL_MS * 5);
    });
    expect(preExpired.current.expiredOrInvalid).toBe(true);
    expect(fetchMock).toHaveBeenCalledTimes(0);

    // 情况 B：首次拉取收到 404 bad_code -> 立即标记 expiredOrInvalid 并彻底停止后续轮询与 WS 唤醒
    const { result: hit404 } = renderHook(() =>
      usePeerRecords('BAD4044040', { isActivePage: true, relayHealth: 'connected' })
    );
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    const callsAfterFirstFail = fetchMock.mock.calls.length;
    expect(callsAfterFirstFail).toBe(2);
    expect(hit404.current.expiredOrInvalid).toBe(true);
    expect(hit404.current.trouble).toBe('bad_code');

    // 快进 10 个轮询周期（150 秒）+ 触发多次 WS 唤醒 -> 严禁再发任何一次请求
    await act(async () => {
      vi.advanceTimersByTime(PEER_POLL_MS * 10);
      wsHandler?.({ type: MessageType.TEAM_PEER_ACTIVITY, data: { code: 'BAD4044040' } });
      setVisibility('hidden');
      setVisibility('visible');
      await Promise.resolve();
    });
    expect(fetchMock).toHaveBeenCalledTimes(callsAfterFirstFail);
  });
});
