/**
 * 中栏数据源（Gate 4A L3/L4 薄适配版）：尾部优先装载、往上翻前插旧页、活会话轮询取增量、编号重排与跨会话防串台。
 */

import { act, renderHook, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import {
  EMPTY_WAIT_MS,
  PAGE_SIZE,
  POLL_INTERVAL_MS,
  clearWorkbenchRecordsCache,
  queueOutcomes,
  useWorkbenchRecords,
  type WorkbenchRecord,
} from '../useWorkbenchRecords';
import { useSessionLedgerStore } from '@/stores/sessionLedgerStore';

const SID = '00a02979-7eb4-5c70-94ae-867c8281e3f6';

function record(seq: number, sessionId = SID): WorkbenchRecord {
  return {
    id: `${sessionId}-rec-${seq}`,
    session_id: sessionId,
    group_id: null,
    seq,
    ts: 1_753_800_000_000 + seq,
    kind: 'agent.say',
    agent_path: [],
    payload: { text: `第 ${seq} 条` },
    raw_available: true,
  };
}

function stubSession(total: () => number) {
  return vi.fn(async (input: RequestInfo | URL) => {
    const url = String(input);
    const sid = decodeURIComponent(url.match(/sessions\/([^/]+)\/records/)?.[1] ?? SID);
    const limit = Number(url.match(/limit=(\d+)/)?.[1] ?? PAGE_SIZE);
    const n = total();
    let seqs: number[];
    if (/[?&]tail=true/.test(url)) {
      const start = Math.max(0, n - limit);
      seqs = Array.from({ length: n - start }, (_, i) => start + i);
    } else {
      const after = Number(url.match(/after=(\d+)/)?.[1] ?? 0);
      const end = Math.min(after + limit, n);
      seqs = Array.from({ length: Math.max(end - after, 0) }, (_, i) => after + i);
    }
    return { ok: true, json: async () => seqs.map((seq) => record(seq, sid)) } as Response;
  });
}

afterEach(() => {
  clearWorkbenchRecordsCache();
  vi.unstubAllGlobals();
});

describe('useWorkbenchRecords', () => {
  it('打开会话取尾部一页，之上还有就报还有', async () => {
    vi.stubGlobal('fetch', stubSession(() => 450));
    const { result } = renderHook(() => useWorkbenchRecords(SID));

    await waitFor(() => expect(result.current.records).toHaveLength(PAGE_SIZE));
    expect(result.current.records[0].seq).toBe(250);
    expect(result.current.records[PAGE_SIZE - 1].seq).toBe(449);
    expect(result.current.hasOlder).toBe(true);

    const urls = vi.mocked(fetch).mock.calls.map((call) => String(call[0]));
    expect(urls[0]).toContain('tail=true');
  });

  it('小会话一次取完，之上没有了', async () => {
    vi.stubGlobal('fetch', stubSession(() => 50));
    const { result } = renderHook(() => useWorkbenchRecords(SID));

    await waitFor(() => expect(result.current.records).toHaveLength(50));
    expect(result.current.records[0].seq).toBe(0);
    expect(result.current.hasOlder).toBe(false);
  });

  it('往上翻把更早的一页前插进来，直到会话开头', async () => {
    vi.stubGlobal('fetch', stubSession(() => 450));
    const { result } = renderHook(() => useWorkbenchRecords(SID));
    await waitFor(() => expect(result.current.records).toHaveLength(PAGE_SIZE));

    await act(() => result.current.loadOlder());
    expect(result.current.records).toHaveLength(400);
    expect(result.current.records[0].seq).toBe(50);
    expect(result.current.hasOlder).toBe(true);

    await act(() => result.current.loadOlder());
    expect(result.current.records).toHaveLength(450);
    expect(result.current.records[0].seq).toBe(0);
    expect(result.current.hasOlder).toBe(false);
  });

  it('活会话轮询取增量，新条目往尾部追加', async () => {
    vi.useFakeTimers();
    try {
      let total = 300;
      vi.stubGlobal('fetch', stubSession(() => total));
      const { result } = renderHook(() => useWorkbenchRecords(SID, { live: true }));
      await act(async () => {});
      expect(result.current.records).toHaveLength(PAGE_SIZE);
      expect(result.current.records[PAGE_SIZE - 1].seq).toBe(299);

      total = 305;
      await act(async () => {
        await vi.advanceTimersByTimeAsync(POLL_INTERVAL_MS + 100);
      });
      expect(result.current.records).toHaveLength(PAGE_SIZE + 5);
      expect(result.current.records[PAGE_SIZE + 4].seq).toBe(304);

      const urls = vi.mocked(fetch).mock.calls.map((call) => String(call[0]));
      expect(urls.some((u) => u.includes('after=299'))).toBe(true);
    } finally {
      vi.useRealTimers();
    }
  });

  it('死会话不轮询，发话后的重拉把它叫醒', async () => {
    vi.useFakeTimers();
    try {
      let total = 300;
      const fetchMock = stubSession(() => total);
      vi.stubGlobal('fetch', fetchMock);
      const { result } = renderHook(() => useWorkbenchRecords(SID));
      await act(async () => {});
      expect(result.current.records).toHaveLength(PAGE_SIZE);

      const callsBefore = fetchMock.mock.calls.length;
      await act(async () => {
        await vi.advanceTimersByTimeAsync(POLL_INTERVAL_MS * 3);
      });
      expect(fetchMock.mock.calls.length).toBe(callsBefore);

      await act(async () => {
        await result.current.reload();
      });
      total = 302;
      await act(async () => {
        await vi.advanceTimersByTimeAsync(POLL_INTERVAL_MS + 100);
      });
      expect(result.current.records).toHaveLength(PAGE_SIZE + 2);
      expect(result.current.records[PAGE_SIZE + 1].seq).toBe(301);
    } finally {
      vi.useRealTimers();
    }
  });

  it('换会话时旧流清掉，从头按尾部重取', async () => {
    const fetchMock = stubSession(() => 450);
    vi.stubGlobal('fetch', fetchMock);
    const { result, rerender } = renderHook(
      ({ sid }) => useWorkbenchRecords(sid),
      { initialProps: { sid: SID } }
    );
    await waitFor(() => expect(result.current.records).toHaveLength(PAGE_SIZE));

    rerender({ sid: 'another-one' });
    await waitFor(() => {
      const urls = fetchMock.mock.calls.map((call) => String(call[0]));
      expect(urls.some((u) => u.includes('another-one') && u.includes('tail=true'))).toBe(true);
    });
    await waitFor(() => expect(result.current.records).toHaveLength(PAGE_SIZE));
  });

  it('尾部一页绝大多数为工具/思考记录导致可见对话不足 40 条时，自动向前补取旧页', async () => {
    const total = 358;
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      const limit = Number(url.match(/limit=(\d+)/)?.[1] ?? PAGE_SIZE);
      let seqs: number[];
      if (/[?&]tail=true/.test(url)) {
        const start = Math.max(0, total - limit);
        seqs = Array.from({ length: total - start }, (_, i) => start + i);
      } else {
        const after = Number(url.match(/after=(\d+)/)?.[1] ?? 0);
        const end = Math.min(after + limit, total);
        seqs = Array.from({ length: Math.max(end - after, 0) }, (_, i) => after + i);
      }
      const rows = seqs.map((seq) => {
        const base = record(seq);
        const isTalk = (seq >= 158 && seq < 162) || (seq >= 0 && seq < 36);
        return {
          ...base,
          kind: isTalk ? ('agent.say' as const) : ('tool.call' as const),
        };
      });
      return { ok: true, json: async () => rows } as Response;
    });
    vi.stubGlobal('fetch', fetchMock);

    const { result } = renderHook(() => useWorkbenchRecords(SID));
    await waitFor(() => expect(result.current.loading).toBe(false));
    await waitFor(() => expect(result.current.records).toHaveLength(358));
    expect(result.current.records[0].seq).toBe(0);
    expect(result.current.hasOlder).toBe(false);
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });
});

describe('只有开在 tmux 里的会话才一直轮询（主人 09-30 定）', () => {
  it('不开在 tmux 里的会话，点开取一次，之后一个请求都不多', async () => {
    vi.useFakeTimers();
    try {
      let total = 300;
      const fetchMock = stubSession(() => total);
      vi.stubGlobal('fetch', fetchMock);
      const { result } = renderHook(() => useWorkbenchRecords(SID, { live: false }));
      await act(async () => {});
      expect(result.current.records).toHaveLength(PAGE_SIZE);
      expect(fetchMock.mock.calls).toHaveLength(1);

      total = 305;
      await act(async () => {
        await vi.advanceTimersByTimeAsync(POLL_INTERVAL_MS * 4);
      });
      expect(fetchMock.mock.calls).toHaveLength(1);
      expect(result.current.records).toHaveLength(PAGE_SIZE);
    } finally {
      vi.useRealTimers();
    }
  });

  it('刚在上一场重拉过，切去一场不开在 tmux 里的，那股热度不跟过去', async () => {
    vi.useFakeTimers();
    try {
      const fetchMock = stubSession(() => 300);
      vi.stubGlobal('fetch', fetchMock);
      const { result, rerender } = renderHook(
        ({ sid }) => useWorkbenchRecords(sid, { live: false }),
        { initialProps: { sid: SID } }
      );
      await act(async () => {});
      await act(async () => {
        await result.current.reload();
      });
      rerender({ sid: 'another-one' });
      await act(async () => {});
      const callsAfterSwitch = fetchMock.mock.calls.length;
      await act(async () => {
        await vi.advanceTimersByTimeAsync(POLL_INTERVAL_MS * 3);
      });
      expect(fetchMock.mock.calls.length).toBe(callsAfterSwitch);
    } finally {
      vi.useRealTimers();
    }
  });
});

describe('换会话时一直摆着「正在加载」，直到这一场取回来', () => {
  it('上一场的慢请求还没回来，新这一场照样取，取回来之前一直是装载态', async () => {
    const releases: Array<() => void> = [];
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      const sid = url.includes('another-one') ? 'another-one' : SID;
      await new Promise<void>((resolve) => releases.push(resolve));
      const rows = [record(0, sid), record(1, sid)];
      return { ok: true, json: async () => rows } as Response;
    });
    vi.stubGlobal('fetch', fetchMock);
    const { result, rerender } = renderHook(
      ({ sid }) => useWorkbenchRecords(sid),
      { initialProps: { sid: SID } }
    );
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1));
    expect(result.current.loading).toBe(true);

    rerender({ sid: 'another-one' });
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2));
    expect(String(fetchMock.mock.calls[1][0])).toContain('another-one');

    await act(async () => {
      releases[0]();
    });
    expect(result.current.loading).toBe(true);
    expect(result.current.records).toHaveLength(0);

    await act(async () => {
      releases[1]();
    });
    await waitFor(() => expect(result.current.loading).toBe(false));
    expect(result.current.records.map((r) => r.session_id)).toEqual(['another-one', 'another-one']);
  });

  it('取回来是空的也算落定：装载态落下，才轮到空态', async () => {
    vi.stubGlobal('fetch', stubSession(() => 0));
    const { result } = renderHook(() => useWorkbenchRecords(SID));
    expect(result.current.loading).toBe(true);
    await waitFor(() => expect(result.current.loading).toBe(false));
    expect(result.current.records).toHaveLength(0);
  });
});

describe('打开的时候档案还是空的', () => {
  it('空手开局的活会话，档案写下第一笔后自己取回来', async () => {
    vi.useFakeTimers();
    try {
      let total = 0;
      vi.stubGlobal('fetch', stubSession(() => total));
      const { result } = renderHook(() => useWorkbenchRecords(SID, { live: true }));
      await act(async () => {});
      expect(result.current.records).toHaveLength(0);

      total = 3;
      await act(async () => {
        await vi.advanceTimersByTimeAsync(POLL_INTERVAL_MS + 100);
      });
      expect(result.current.records).toHaveLength(3);
      expect(result.current.records[0].seq).toBe(0);
    } finally {
      vi.useRealTimers();
    }
  });

  it('会话转成「在跑」那一刻当场补取，不必等下一趟轮询', async () => {
    let total = 0;
    vi.stubGlobal('fetch', stubSession(() => total));
    const { result, rerender } = renderHook(
      ({ live }) => useWorkbenchRecords(SID, { live }),
      { initialProps: { live: false } }
    );
    await waitFor(() => expect(result.current.loading).toBe(false));
    expect(result.current.records).toHaveLength(0);

    total = 3;
    rerender({ live: true });
    await waitFor(() => expect(result.current.records).toHaveLength(3));
  });

  it('不开在 tmux 里、首取为空的那一场，只再问一阵就停', async () => {
    vi.useFakeTimers();
    try {
      let total = 0;
      const fetchMock = stubSession(() => total);
      vi.stubGlobal('fetch', fetchMock);
      const { result } = renderHook(() => useWorkbenchRecords(SID, { live: false }));
      await act(async () => {});

      total = 2;
      await act(async () => {
        await vi.advanceTimersByTimeAsync(POLL_INTERVAL_MS + 100);
      });
      expect(result.current.records).toHaveLength(2);
    } finally {
      vi.useRealTimers();
    }
  });

  it('真正空的老会话，问满那一阵就不再问', async () => {
    vi.useFakeTimers();
    try {
      const fetchMock = stubSession(() => 0);
      vi.stubGlobal('fetch', fetchMock);
      renderHook(() => useWorkbenchRecords(SID, { live: false }));
      await act(async () => {});
      await act(async () => {
        await vi.advanceTimersByTimeAsync(EMPTY_WAIT_MS + POLL_INTERVAL_MS);
      });
      const settled = fetchMock.mock.calls.length;
      await act(async () => {
        await vi.advanceTimersByTimeAsync(POLL_INTERVAL_MS * 5);
      });
      expect(fetchMock.mock.calls.length).toBe(settled);
    } finally {
      vi.useRealTimers();
    }
  });
});

describe('跨会话快速切换并发推送防串台回归（parent e6930012 -> child 1dfc716f）', () => {
  it('从活跃父会话快速切至已完成子会话期间，父会话并发推送与在途响应绝不污染子会话记录', async () => {
    const parentSid = 'e6930012-a8b6-4679-a236-0488ede1914f';
    const childSid = '1dfc716f-1a74-42cc-a77c-ea030ca8e533';

    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        const sid = decodeURIComponent(url.match(/sessions\/([^/]+)\/records/)?.[1] ?? '');
        if (sid === parentSid) {
          return { ok: true, json: async () => [record(0, parentSid), record(1, parentSid)] } as Response;
        }
        return { ok: true, json: async () => [record(0, childSid)] } as Response;
      })
    );

    const { result, rerender } = renderHook(
      ({ sid, live }) => useWorkbenchRecords(sid, { live }),
      { initialProps: { sid: parentSid, live: true } }
    );
    await waitFor(() => expect(result.current.records).toHaveLength(2));

    // 快速切到已完成子会话
    rerender({ sid: childSid, live: false });
    await waitFor(() => {
      expect(result.current.recordsSessionId).toBe(childSid);
      expect(result.current.records).toHaveLength(1);
    });

    // 模拟父会话仍持续推送 WS 增量（分别按父 ID 推与错误标成子 ID 但携带父 session_id）
    act(() => {
      useSessionLedgerStore.getState().appendPushedRecords(parentSid, [record(2, parentSid)]);
      useSessionLedgerStore.getState().appendPushedRecords(childSid, [record(3, parentSid)]);
    });

    expect(result.current.records.map((r) => r.session_id)).toEqual([childSid]);
    expect(result.current.records.map((r) => r.id)).toEqual([`${childSid}-rec-0`]);
  });
});

describe('插话队列：入队的那句话后来怎么了', () => {
  function op(seq: number, operation: string, content = ''): WorkbenchRecord {
    return {
      ...record(seq),
      id: `rec-${seq}`,
      kind: 'session.state',
      payload: { field: 'queue-operation', pointer: true, operation, content },
    };
  }

  it('没有后续就还在排；移除按原文摘成已并入，出队按先进先出弹成独立一轮', () => {
    const out = queueOutcomes([
      op(0, 'enqueue', '甲'),
      op(1, 'enqueue', '乙'),
      op(2, 'enqueue', '丙'),
      op(3, 'remove', '乙'),
      op(4, 'dequeue'),
    ]);
    expect(out.get('rec-0')).toBe('submitted');
    expect(out.get('rec-1')).toBe('absorbed');
    expect(out.get('rec-2')).toBe('pending');
  });
});

describe('这场会话的编号被重排过', () => {
  function stubArchive(ids: () => string[]) {
    return vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      const limit = Number(url.match(/limit=(\d+)/)?.[1] ?? PAGE_SIZE);
      const all = ids().map((id, seq) => ({ ...record(seq), id }));
      const body = /[?&]tail=true/.test(url)
        ? all.slice(Math.max(0, all.length - limit))
        : all
            .filter((r) => r.seq >= Number(url.match(/after=(\d+)/)?.[1] ?? 0))
            .slice(0, limit);
      return { ok: true, json: async () => body } as Response;
    });
  }

  it('号往前挪了一格，新写下来的那句话照样取得回来', async () => {
    vi.useFakeTimers();
    try {
      let ids = ['a0', 'a1', 'a2', 'ledger', 'a4', 'a5'];
      vi.stubGlobal('fetch', stubArchive(() => ids));
      const { result } = renderHook(() => useWorkbenchRecords(SID, { live: true }));
      await act(async () => {});
      expect(result.current.records.map((r) => r.id)).toEqual(ids);

      ids = ['a0', 'a1', 'a2', 'a4', 'a5', '人刚说的那句'];
      await act(async () => {
        await vi.advanceTimersByTimeAsync(POLL_INTERVAL_MS + 100);
      });

      expect(result.current.records.map((r) => r.id)).toContain('人刚说的那句');
    } finally {
      vi.useRealTimers();
    }
  });

  it('号没动就只追加真的新内容，作对照多要的那一条不留下重影', async () => {
    vi.useFakeTimers();
    try {
      let ids = ['a0', 'a1', 'a2'];
      vi.stubGlobal('fetch', stubArchive(() => ids));
      const { result } = renderHook(() => useWorkbenchRecords(SID, { live: true }));
      await act(async () => {});

      ids = ['a0', 'a1', 'a2', 'a3'];
      await act(async () => {
        await vi.advanceTimersByTimeAsync(POLL_INTERVAL_MS + 100);
      });

      expect(result.current.records.map((r) => r.id)).toEqual(['a0', 'a1', 'a2', 'a3']);
    } finally {
      vi.useRealTimers();
    }
  });
});
