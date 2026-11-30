/**
 * 前端会话记录 LRU 缓存、首屏立即渲染 + 后台非阻塞补页、以及切会话 AbortController 中止。
 */
import { act, renderHook, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import {
  clearWorkbenchRecordsCache,
  PAGE_SIZE,
  RECORDS_CACHE_MAX_SESSIONS,
  useWorkbenchRecords,
  type WorkbenchRecord,
} from '../useWorkbenchRecords';

function makeRecord(
  sessionId: string,
  seq: number,
  kind: WorkbenchRecord['kind'] = 'agent.say'
): WorkbenchRecord {
  return {
    id: `${sessionId}-rec-${seq}`,
    session_id: sessionId,
    group_id: null,
    seq,
    ts: 1_753_800_000_000 + seq,
    kind,
    agent_path: [],
    payload: { text: `${sessionId} 第 ${seq} 条` },
    raw_available: true,
  };
}

function createDeferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason?: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

function createAbortError(): Error {
  const err = new Error('The operation was aborted.');
  err.name = 'AbortError';
  return err;
}

describe('useWorkbenchRecords 缓存、非阻塞补页与请求中止', () => {
  beforeEach(() => {
    clearWorkbenchRecordsCache();
  });

  afterEach(() => {
    clearWorkbenchRecordsCache();
    vi.unstubAllGlobals();
  });

  it('切到 A → 切到 B → 切回 A 时，A 立刻 0ms 展示缓存记录且 loading === false，同时后台静默拉取增量更新', async () => {
    const totals: Record<string, number> = {
      'sess-a': 250,
      'sess-b': 220,
    };
    const refreshDeferred = createDeferred<Response>();
    let holdSessionAIncremental = false;

    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      const sid = decodeURIComponent(url.match(/sessions\/([^/]+)\/records/)?.[1] ?? '');
      const limit = Number(url.match(/limit=(\d+)/)?.[1] ?? PAGE_SIZE);
      const total = totals[sid] ?? 0;

      if (sid === 'sess-a' && holdSessionAIncremental && /[?&]after=/.test(url)) {
        return refreshDeferred.promise;
      }

      let seqs: number[];
      if (/[?&]tail=true/.test(url)) {
        const start = Math.max(0, total - limit);
        seqs = Array.from({ length: total - start }, (_, i) => start + i);
      } else {
        const after = Number(url.match(/after=(\d+)/)?.[1] ?? 0);
        const end = Math.min(after + limit, total);
        seqs = Array.from({ length: Math.max(end - after, 0) }, (_, i) => after + i);
      }
      return {
        ok: true,
        json: async () => seqs.map((seq) => makeRecord(sid, seq)),
      } as Response;
    });
    vi.stubGlobal('fetch', fetchMock);

    const { result, rerender } = renderHook(
      ({ sid }) => useWorkbenchRecords(sid),
      { initialProps: { sid: 'sess-a' as string | null } }
    );

    await waitFor(() => {
      expect(result.current.loading).toBe(false);
      expect(result.current.records).toHaveLength(PAGE_SIZE);
    });
    expect(result.current.records[0].seq).toBe(50);
    expect(result.current.records[PAGE_SIZE - 1].seq).toBe(249);
    expect(result.current.hasOlder).toBe(true);

    // 切到 B
    rerender({ sid: 'sess-b' });
    await waitFor(() => {
      expect(result.current.loading).toBe(false);
      expect(result.current.recordsSessionId).toBe('sess-b');
      expect(result.current.records).toHaveLength(PAGE_SIZE);
    });
    expect(result.current.records[PAGE_SIZE - 1].seq).toBe(219);

    // 在切回 A 之前，假设 A 后台新长了 2 条消息，且增量刷新请求暂时挂起
    totals['sess-a'] = 252;
    holdSessionAIncremental = true;

    rerender({ sid: 'sess-a' });

    // 切回 A 的当帧即命中缓存：0ms 展示历史，loading 为 false，不闪白屏
    expect(result.current.loading).toBe(false);
    expect(result.current.recordsSessionId).toBe('sess-a');
    expect(result.current.records).toHaveLength(PAGE_SIZE);
    expect(result.current.records[0].seq).toBe(50);
    expect(result.current.records[PAGE_SIZE - 1].seq).toBe(249);
    expect(result.current.hasOlder).toBe(true);

    // 同时后台静默发起了一次增量刷新（after=249）
    const calls = fetchMock.mock.calls.map((c) => String(c[0]));
    expect(calls.some((u) => u.includes('sess-a') && u.includes('after=249'))).toBe(true);

    // 放行后台增量请求，新消息无缝追加
    await act(async () => {
      refreshDeferred.resolve({
        ok: true,
        json: async () => [
          makeRecord('sess-a', 249),
          makeRecord('sess-a', 250),
          makeRecord('sess-a', 251),
        ],
      } as Response);
      await refreshDeferred.promise;
    });

    await waitFor(() => expect(result.current.records).toHaveLength(PAGE_SIZE + 2));
    expect(result.current.loading).toBe(false);
    expect(result.current.records[result.current.records.length - 1].seq).toBe(251);
  });

  it('loadTail 首屏拿到第一页后即刻退出 loading 并展示首屏记录，后续补页在后台前插且不重新触发首屏 loading', async () => {
    const total = 358;
    const backfillDeferred = createDeferred<Response>();

    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      const limit = Number(url.match(/limit=(\d+)/)?.[1] ?? PAGE_SIZE);
      if (/[?&]tail=true/.test(url)) {
        const start = Math.max(0, total - limit);
        const rows = Array.from({ length: total - start }, (_, i) => {
          const seq = start + i;
          // 首屏 200 条（158..357）里只有 4 条对话，触发后台补页
          const kind = seq >= 158 && seq < 162 ? 'agent.say' : 'tool.call';
          return makeRecord('sess-backfill', seq, kind);
        });
        return { ok: true, json: async () => rows } as Response;
      }
      // 第二页补页请求先挂起，验证首屏已经渲染且退出 loading
      return backfillDeferred.promise;
    });
    vi.stubGlobal('fetch', fetchMock);

    const { result } = renderHook(() => useWorkbenchRecords('sess-backfill'));

    // 首屏一回来就退出 loading 并展示 200 条，同时后台补页举起 loadingOlder
    await waitFor(() => {
      expect(result.current.loading).toBe(false);
      expect(result.current.records).toHaveLength(PAGE_SIZE);
    });
    expect(result.current.records[0].seq).toBe(158);
    expect(result.current.records[PAGE_SIZE - 1].seq).toBe(357);
    expect(result.current.hasOlder).toBe(true);
    await waitFor(() => expect(result.current.loadingOlder).toBe(true));
    expect(result.current.loading).toBe(false);

    // 放行后台补页（0..157）
    const olderRows = Array.from({ length: 158 }, (_, seq) =>
      makeRecord('sess-backfill', seq, seq < 36 ? 'agent.say' : 'tool.call')
    );
    await act(async () => {
      backfillDeferred.resolve({
        ok: true,
        json: async () => olderRows,
      } as Response);
      await backfillDeferred.promise;
    });

    await waitFor(() => {
      expect(result.current.loadingOlder).toBe(false);
      expect(result.current.records).toHaveLength(358);
    });
    expect(result.current.loading).toBe(false);
    expect(result.current.records[0].seq).toBe(0);
    expect(result.current.hasOlder).toBe(false);
  });

  it('快速连切 A → B 时，A 的在飞请求收到 AbortSignal 中止信号且不报错', async () => {
    const signalsBySession = new Map<string, AbortSignal | undefined>();

    const fetchMock = vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const sid = decodeURIComponent(url.match(/sessions\/([^/]+)\/records/)?.[1] ?? '');
      const signal = init?.signal ?? undefined;
      signalsBySession.set(sid, signal);

      if (sid === 'sess-a') {
        return new Promise<Response>((_resolve, reject) => {
          if (signal?.aborted) {
            reject(createAbortError());
            return;
          }
          signal?.addEventListener('abort', () => reject(createAbortError()), { once: true });
        });
      }

      return Promise.resolve({
        ok: true,
        json: async () => [makeRecord('sess-b', 0), makeRecord('sess-b', 1)],
      } as Response);
    });
    vi.stubGlobal('fetch', fetchMock);

    const { result, rerender } = renderHook(
      ({ sid }) => useWorkbenchRecords(sid),
      { initialProps: { sid: 'sess-a' as string | null } }
    );

    await waitFor(() => expect(signalsBySession.has('sess-a')).toBe(true));
    const signalA = signalsBySession.get('sess-a');
    expect(signalA).toBeDefined();
    expect(signalA?.aborted).toBe(false);

    // 立刻切到 B
    rerender({ sid: 'sess-b' });

    // A 的请求立即收到 abort 信号
    expect(signalA?.aborted).toBe(true);

    // B 正常加载完成，且无任何错误写入 error 状态
    await waitFor(() => {
      expect(result.current.loading).toBe(false);
      expect(result.current.recordsSessionId).toBe('sess-b');
      expect(result.current.records).toHaveLength(2);
    });
    expect(result.current.error).toBeNull();
  });

  it('缓存超过 RECORDS_CACHE_MAX_SESSIONS 上限时按 LRU 淘汰最早未访问会话', async () => {
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      const sid = decodeURIComponent(url.match(/sessions\/([^/]+)\/records/)?.[1] ?? '');
      if (/[?&]tail=true/.test(url)) {
        return {
          ok: true,
          json: async () => [makeRecord(sid, 0)],
        } as Response;
      }
      return {
        ok: true,
        json: async () => [makeRecord(sid, 0)],
      } as Response;
    });
    vi.stubGlobal('fetch', fetchMock);

    const { result, rerender } = renderHook(
      ({ sid }) => useWorkbenchRecords(sid),
      { initialProps: { sid: 'sess-0' as string | null } }
    );

    // 依次访问 sess-0 .. sess-(MAX-1)，填满缓存
    for (let i = 0; i < RECORDS_CACHE_MAX_SESSIONS; i++) {
      const sid = `sess-${i}`;
      rerender({ sid });
      await waitFor(() => {
        expect(result.current.loading).toBe(false);
        expect(result.current.recordsSessionId).toBe(sid);
      });
    }

    // 再次访问 sess-0，刷新其 LRU 位置（此时最久未访问的是 sess-1）
    rerender({ sid: 'sess-0' });
    expect(result.current.loading).toBe(false);
    expect(result.current.recordsSessionId).toBe('sess-0');

    // 访问第 MAX+1 个新会话，触发 LRU 淘汰：应淘汰 sess-1，保留 sess-0
    rerender({ sid: 'sess-overflow' });
    await waitFor(() => {
      expect(result.current.loading).toBe(false);
      expect(result.current.recordsSessionId).toBe('sess-overflow');
    });

    fetchMock.mockClear();

    // 切回 sess-0：仍在缓存中，立即展示且发的是增量 after=0 而非 tail=true
    rerender({ sid: 'sess-0' });
    expect(result.current.loading).toBe(false);
    expect(result.current.recordsSessionId).toBe('sess-0');
    await waitFor(() => expect(fetchMock).toHaveBeenCalled());
    const sess0Urls = fetchMock.mock.calls.map((c) => String(c[0]));
    expect(sess0Urls.some((u) => u.includes('sess-0') && u.includes('after=0'))).toBe(true);
    expect(sess0Urls.some((u) => u.includes('sess-0') && u.includes('tail=true'))).toBe(false);

    fetchMock.mockClear();

    // 切回 sess-1：已被 LRU 淘汰，必须重新走 tail=true 拉取
    rerender({ sid: 'sess-1' });
    await waitFor(() => {
      expect(result.current.loading).toBe(false);
      expect(result.current.recordsSessionId).toBe('sess-1');
    });
    const sess1Urls = fetchMock.mock.calls.map((c) => String(c[0]));
    expect(sess1Urls.some((u) => u.includes('sess-1') && u.includes('tail=true'))).toBe(true);
  });
});
