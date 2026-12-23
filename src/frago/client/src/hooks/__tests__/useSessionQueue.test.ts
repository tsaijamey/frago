/**
 * useSessionQueue 单元测试：验证服务端权威门控消费（effective_blocked_by_card / head_is_card_answer / stop_turn_id）、
 * 极简乐观核销、自动注入与队列删除/重排乐观意图及失败提示（已清退退役的前端 530 行双写 Shell 分词与轮次切分旧测）。
 */

import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, renderHook, waitFor } from '@testing-library/react';
import { getWebSocketClient, MessageType, type WebSocketMessage } from '@/api/websocket';
import type { WorkbenchRecord } from '@/hooks/useWorkbenchRecords';
import { useSessionQueue } from '@/hooks/useSessionQueue';
import { getIntentLifecycleState } from '@/ontology/runtime';
import { getSessionSyncEngine, resetSessionSyncEngine } from '@/services/sessionSyncEngine';
import { useSessionLedgerStore } from '@/stores/sessionLedgerStore';
import { loadYaml } from '@/utils/decisionBlock';

const SID = '00a02979-7eb4-5c70-94ae-867c8281e3f6';

const FENCE_CARD = `请确认方案：

\`\`\`answer-needed-by-human
question: 是否执行迁移？
options:
  - key: A
    label: 立即迁移
    will: 执行数据库迁移脚本
  - key: B
    label: 暂不迁移
    will: 保持现状
\`\`\``;

function makeRecord(
  seq: number,
  kind: WorkbenchRecord['kind'],
  payload: Record<string, unknown>,
  groupId: string | null = null,
  ts?: number
): WorkbenchRecord {
  return {
    id: `rec-${seq}`,
    session_id: SID,
    group_id: groupId,
    seq,
    // 默认步长 1 秒：正常工具流的间隔，绝不触发静默切分。要构造长静默跨段的用例显式传 ts。
    ts: ts ?? 1_700_000_000_000 + seq * 1000,
    kind,
    agent_path: [],
    payload,
    raw_available: true,
  };
}

function normalTurn(turnIdx: number, baseSeq: number): WorkbenchRecord[] {
  return [
    makeRecord(baseSeq, 'user.say', { text: `提问 ${turnIdx}` }),
    makeRecord(baseSeq + 1, 'agent.say', { text: `回复 ${turnIdx}` }, `g-${turnIdx}`),
  ];
}

beforeAll(async () => {
  await loadYaml();
});

describe('useSessionQueue 权威门控消费与乐观意图回归', () => {
  beforeEach(() => {
    useSessionLedgerStore.getState().reset();
    vi.useFakeTimers({ shouldAdvanceTime: true });
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it('优先消费服务端下发的 effective_blocked_by_card / head_is_card_answer / stop_turn_id，而非前端重算', async () => {
    const queueItems = [
      { id: 'q-1', text: '普通后续指令', skills: [], attachments: 0, created_at: 1000 },
    ];
    let drainCalls = 0;
    const fetchMock = vi.fn(async (url: string, init?: RequestInit) => {
      if (url.endsWith('/queue') && (!init?.method || init.method === 'GET')) {
        return new Response(
          JSON.stringify({
            sid: SID,
            items: queueItems,
            queue_rev: 5,
            session_stopped: true,
            stop_turn_id: 'srv-stop-turn-99',
            blocked_by_card: true,
            effective_blocked_by_card: true,
            head_is_card_answer: false,
          }),
          { status: 200 }
        );
      }
      if (url.endsWith('/queue/drain')) {
        drainCalls += 1;
        return new Response(JSON.stringify({ sid: SID, injected: false, items: queueItems }), {
          status: 200,
        });
      }
      return new Response(JSON.stringify({}), { status: 200 });
    });
    vi.stubGlobal('fetch', fetchMock);

    // 即使 records 里没有卡片（例如旧片段或纯文本），只要服务端权威报 effective_blocked_by_card=true 即严格阻断
    const records = normalTurn(1, 10);
    const { result } = renderHook(() =>
      useSessionQueue(SID, {
        records,
        recordsSessionId: SID,
        running: false,
      })
    );

    await waitFor(() => expect(result.current.stopTurnId).toBe('srv-stop-turn-99'));
    expect(result.current.blockedByCard).toBe(true);

    await act(async () => {
      vi.advanceTimersByTime(500);
    });
    expect(drainCalls).toBe(0);
  });

  it('move() 重排走 queue_reorder OptimisticIntent：在途即时呈现新序但不污写权威切片，失败后恢复原序并落盘 queue_reorder_failed', async () => {
    const q1 = { id: 'q-1', text: '第一项', skills: [], attachments: 0, created_at: 1000 };
    const q2 = { id: 'q-2', text: '第二项', skills: [], attachments: 0, created_at: 2000 };
    let resolvePut!: (res: Response) => void;

    const fetchMock = vi.fn(async (url: string, init?: RequestInit) => {
      if (url.endsWith('/queue') && (!init?.method || init.method === 'GET')) {
        return new Response(
          JSON.stringify({ sid: SID, items: [q1, q2], queue_rev: 3 }),
          { status: 200 }
        );
      }
      if (url.endsWith('/queue') && init?.method === 'PUT') {
        return await new Promise<Response>((resolve) => {
          resolvePut = resolve;
        });
      }
      return new Response(JSON.stringify({}), { status: 200 });
    });
    vi.stubGlobal('fetch', fetchMock);

    const { result } = renderHook(() =>
      useSessionQueue(SID, {
        records: [],
        recordsSessionId: SID,
        running: true,
      })
    );
    await waitFor(() => expect(result.current.items.map((it) => it.id)).toEqual(['q-1', 'q-2']));

    let movePromise!: Promise<boolean>;
    act(() => {
      movePromise = result.current.move('q-2', 'up');
    });

    // 在途期：展示视图立刻按乐观意图显示 [q-2, q-1]，而底层权威 queue.items 严守 Gate 3 保持原序 [q-1, q-2]
    expect(result.current.items.map((it) => it.id)).toEqual(['q-2', 'q-1']);
    expect(
      useSessionLedgerStore.getState().sessionsById[SID].queue.items.map((it) => it.id)
    ).toEqual(['q-1', 'q-2']);

    // 后端返回 500：意图转 failed(queue_reorder_failed) 供 ComposerNotice 提示，列表恢复权威原序
    let ok = true;
    await act(async () => {
      resolvePut(new Response(JSON.stringify({ detail: 'boom' }), { status: 500 }));
      ok = await movePromise;
    });
    expect(ok).toBe(false);
    expect(result.current.items.map((it) => it.id)).toEqual(['q-1', 'q-2']);
    const failedIntent = useSessionLedgerStore
      .getState()
      .sessionsById[SID].optimistic.find((it) => it.kind === 'queue_reorder');
    expect(failedIntent).toBeDefined();
    expect(getIntentLifecycleState(failedIntent!)).toBe('failed');
    expect(failedIntent!.errorCode).toBe('queue_reorder_failed');
  });
});

describe('useSessionQueue 自动注入联动', () => {
  beforeEach(() => {
    useSessionLedgerStore.getState().reset();
    vi.useFakeTimers({ shouldAdvanceTime: true });
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it('当会话从 running 变为 stop 且 [end, end-5] 无交互卡时，自动调用 drain 注入最早一条并删除', async () => {
    const queueItems = [
      { id: 'q-1', text: '最早的一条消息', skills: [], attachments: 0, created_at: 1000 },
      { id: 'q-2', text: '第二条消息', skills: [], attachments: 0, created_at: 2000 },
    ];
    const fetchMock = vi.fn(async (url: string, init?: RequestInit) => {
      if (url.endsWith('/queue') && (!init || !init.method || init.method === 'GET')) {
        return {
          ok: true,
          status: 200,
          json: async () => ({ sid: SID, items: queueItems }),
        } as unknown as Response;
      }
      if (url.endsWith('/queue/drain') && init?.method === 'POST') {
        const popped = queueItems.shift() ?? null;
        return {
          ok: true,
          status: 200,
          json: async () => ({
            sid: SID,
            injected: Boolean(popped),
            reason: 'ok',
            item: popped,
            items: [...queueItems],
          }),
        } as unknown as Response;
      }
      return { ok: true, status: 200, json: async () => ({}) } as unknown as Response;
    });
    vi.stubGlobal('fetch', fetchMock);

    const onInjected = vi.fn();
    const records = normalTurn(1, 10);

    // 1. running=true 时不触发 drain
    const { result, rerender } = renderHook(
      ({ running, recs }) =>
        useSessionQueue(SID, {
          records: recs,
          recordsSessionId: SID,
          running,
          onInjected,
        }),
      { initialProps: { running: true, recs: records } }
    );

    await waitFor(() => expect(result.current.items).toHaveLength(2));
    await act(async () => {
      vi.advanceTimersByTime(500);
    });
    expect(onInjected).not.toHaveBeenCalled();

    // 2. running=false（会话 stop）且 [end, end-5] 无交互卡：自动注入最早一条 q-1，队列只剩 q-2
    rerender({ running: false, recs: records });
    await act(async () => {
      vi.advanceTimersByTime(500);
    });
    await waitFor(() => expect(onInjected).toHaveBeenCalledTimes(1));
    expect(onInjected.mock.calls[0][0].id).toBe('q-1');
    expect(result.current.items.map((it) => it.id)).toEqual(['q-2']);
  });

  it('queue_suspended=true 时即使会话停下也严格阻断自动 drain，防止旧排队抢跑', async () => {
    const queueItems = [
      { id: 'q-1', text: '被挂起的排队任务', skills: [], attachments: 0, created_at: 1000 },
    ];
    let drainCalls = 0;
    const fetchMock = vi.fn(async (url: string, init?: RequestInit) => {
      if (url.endsWith('/queue') && (!init || !init.method || init.method === 'GET')) {
        return {
          ok: true,
          status: 200,
          json: async () => ({
            sid: SID,
            items: queueItems,
            queue_suspended: true,
            block_reason: 'queue_suspended',
            abort_epoch: 3,
          }),
        } as unknown as Response;
      }
      if (url.endsWith('/queue/drain') && init?.method === 'POST') {
        drainCalls += 1;
      }
      return { ok: true, status: 200, json: async () => ({}) } as unknown as Response;
    });
    vi.stubGlobal('fetch', fetchMock);

    const onInjected = vi.fn();
    const records = normalTurn(1, 10);
    const { result } = renderHook(() =>
      useSessionQueue(SID, {
        records,
        recordsSessionId: SID,
        running: false,
        onInjected,
      })
    );

    await waitFor(() => expect(result.current.items).toHaveLength(1));
    expect(result.current.queueSuspended).toBe(true);
    expect(result.current.blockReason).toBe('queue_suspended');
    expect(result.current.abortEpoch).toBe(3);

    await act(async () => {
      vi.advanceTimersByTime(500);
    });
    expect(drainCalls).toBe(0);
    expect(onInjected).not.toHaveBeenCalled();
  });

  it('POST /queue 挂起期间 0ms 立即展示乐观占位，连发与早到 WS 推送不误删在途条目且无重复，失败精准回滚', async () => {
    const ws = getWebSocketClient();
    const queueHandlers: Array<(msg: WebSocketMessage) => void> = [];
    const origOn = ws.on.bind(ws);
    const onSpy = vi.spyOn(ws, 'on').mockImplementation((type, handler) => {
      if (type === MessageType.SESSION_QUEUE_UPDATE) {
        queueHandlers.push(handler);
      }
      return origOn(type, handler);
    });
    const pendingResolvers: Array<(res: Response) => void> = [];
    const pendingRejectors: Array<(err: Error) => void> = [];

    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith('/queue') && (!init?.method || init.method === 'GET')) {
        return new Response(JSON.stringify({ sid: 'sess-opt', items: [] }), { status: 200 });
      }
      if (url.endsWith('/queue') && init?.method === 'POST') {
        return await new Promise<Response>((resolve, reject) => {
          pendingResolvers.push(resolve);
          pendingRejectors.push(reject);
        });
      }
      return new Response(JSON.stringify({}), { status: 200 });
    });
    vi.stubGlobal('fetch', fetchMock);

    try {
      resetSessionSyncEngine();
      getSessionSyncEngine().start();
      const { result } = renderHook(() =>
        useSessionQueue('sess-opt', {
          records: [],
          recordsSessionId: 'sess-opt',
          running: true,
        })
      );
      await act(async () => {
        await Promise.resolve();
      });

      // 连发两条，HTTP 均未返回
      let p1!: Promise<unknown>;
      let p2!: Promise<unknown>;
      act(() => {
        p1 = result.current.enqueue('第一条任务', [], [], []);
        p2 = result.current.enqueue('第二条任务', [], [], []);
      });
      expect(result.current.items).toHaveLength(2);
      expect(result.current.items[0].text).toBe('第一条任务');
      expect(result.current.items[0].optimistic).toBe(true);
      expect(result.current.items[1].text).toBe('第二条任务');
      expect(result.current.items[1].optimistic).toBe(true);

      // WS 广播早于两条 HTTP 返回到达，仅带回第一条已落盘条目：
      // 1) 第一条不双影；2) 仍在途的第二条占位绝不被误抹除
      const srvItem1 = {
        id: 'q-srv-1',
        text: '第一条任务',
        skills: [],
        attachments: 0,
        created_at: Date.now(),
      };
      act(() => {
        for (const fn of queueHandlers) {
          fn({
            type: MessageType.SESSION_QUEUE_UPDATE,
            timestamp: new Date().toISOString(),
            data: {
              session_id: 'sess-opt',
              items: [srvItem1],
            },
          });
        }
      });
      expect(result.current.items).toHaveLength(2);
      expect(result.current.items[0].id).toBe('q-srv-1');
      expect(result.current.items[0].optimistic).toBeUndefined();
      expect(result.current.items[1].text).toBe('第二条任务');
      expect(result.current.items[1].optimistic).toBe(true);

      // 第一条 HTTP 返回，第二条仍保持占位；随后第二条失败回滚
      await act(async () => {
        pendingResolvers[0](
          new Response(JSON.stringify({ sid: 'sess-opt', item: srvItem1, items: [srvItem1] }), {
            status: 200,
          })
        );
        await p1;
      });
      expect(result.current.items).toHaveLength(2);
      expect(result.current.items[1].optimistic).toBe(true);

      let caughtErr: unknown = null;
      await act(async () => {
        pendingRejectors[1](new Error('network boom'));
        try {
          await p2;
        } catch (e) {
          caughtErr = e;
        }
      });
      expect(caughtErr).toBeInstanceOf(Error);
      expect(result.current.items).toHaveLength(1);
      expect(result.current.items[0].id).toBe('q-srv-1');
    } finally {
      resetSessionSyncEngine();
      onSpy.mockRestore();
    }
  });

  it('仅有未落盘乐观占位条目且会话空闲时，不会误触发 drainSessionQueue', async () => {
    let drainCalls = 0;
    let resolveEnqueue!: (res: Response) => void;
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith('/queue') && (!init?.method || init.method === 'GET')) {
        return new Response(JSON.stringify({ sid: 'sess-opt-idle', items: [] }), { status: 200 });
      }
      if (url.endsWith('/queue') && init?.method === 'POST') {
        return await new Promise<Response>((resolve) => {
          resolveEnqueue = resolve;
        });
      }
      if (url.endsWith('/queue/drain')) {
        drainCalls += 1;
        return new Response(JSON.stringify({ sid: 'sess-opt-idle', injected: false, items: [] }), {
          status: 200,
        });
      }
      return new Response(JSON.stringify({}), { status: 200 });
    });
    vi.stubGlobal('fetch', fetchMock);

    const stopRecord: WorkbenchRecord = {
      id: 'rec-stop-1',
      session_id: 'sess-opt-idle',
      seq: 1,
      raw_available: true,
      kind: 'agent.say',
      ts: 1000,
      agent_path: [],
      group_id: 'g1',
      payload: { text: '本轮已完成' },
    };

    const { result } = renderHook(() =>
      useSessionQueue('sess-opt-idle', {
        records: [stopRecord],
        recordsSessionId: 'sess-opt-idle',
        running: false,
      })
    );
    await act(async () => {
      await Promise.resolve();
    });

    act(() => {
      void result.current.enqueue('乐观占位消息', [], [], []);
    });
    expect(result.current.items).toHaveLength(1);
    expect(result.current.items[0].optimistic).toBe(true);

    await act(async () => {
      vi.advanceTimersByTime(600);
    });
    expect(drainCalls).toBe(0);

    // 清理挂起 promise
    await act(async () => {
      resolveEnqueue(
        new Response(
          JSON.stringify({
            sid: 'sess-opt-idle',
            item: { id: 'q-real', text: '乐观占位消息', skills: [], attachments: 0, created_at: 2000 },
            items: [{ id: 'q-real', text: '乐观占位消息', skills: [], attachments: 0, created_at: 2000 }],
          }),
          { status: 200 }
        )
      );
      await Promise.resolve();
    });
  });

  it('末尾存在待确认交互卡时，队首为【answer】不判 blockedByCard 且停稳后自动 drain；队首为普通消息仍阻断', async () => {
    const queueItems = [
      { id: 'q-ans', text: '【answer】A · 立即迁移 —— 执行数据库迁移脚本', skills: [], attachments: 0, created_at: 1000 },
      { id: 'q-norm', text: '顺便再检查一下日志', skills: [], attachments: 0, created_at: 2000 },
    ];
    let drainCalls = 0;
    const fetchMock = vi.fn(async (url: string, init?: RequestInit) => {
      if (url.endsWith('/queue') && (!init || !init.method || init.method === 'GET')) {
        return {
          ok: true,
          status: 200,
          json: async () => ({ sid: SID, items: [...queueItems] }),
        } as unknown as Response;
      }
      if (url.endsWith('/queue/drain') && init?.method === 'POST') {
        drainCalls += 1;
        const popped = queueItems.shift() ?? null;
        return {
          ok: true,
          status: 200,
          json: async () => ({
            sid: SID,
            injected: Boolean(popped),
            reason: 'ok',
            item: popped,
            items: [...queueItems],
          }),
        } as unknown as Response;
      }
      return { ok: true, status: 200, json: async () => ({}) } as unknown as Response;
    });
    vi.stubGlobal('fetch', fetchMock);

    const onInjected = vi.fn();
    const cardRecords: WorkbenchRecord[] = [
      makeRecord(1, 'user.say', { text: '开始部署' }),
      makeRecord(2, 'agent.say', { text: FENCE_CARD }, 'g-card'),
    ];

    const { result, rerender } = renderHook(
      ({ running }) =>
        useSessionQueue(SID, {
          records: cardRecords,
          recordsSessionId: SID,
          running,
          onInjected,
        }),
      { initialProps: { running: true } }
    );

    await waitFor(() => expect(result.current.items).toHaveLength(2));
    // 队首是【answer】：即使会话末尾有待确认卡片，也不得误判 blockedByCard
    expect(result.current.blockedByCard).toBe(false);

    // 会话停稳后立即自动 drain 队首【answer】
    rerender({ running: false });
    await act(async () => {
      vi.advanceTimersByTime(500);
    });
    await waitFor(() => expect(onInjected).toHaveBeenCalledTimes(1));
    expect(drainCalls).toBe(1);
    expect(onInjected.mock.calls[0][0].id).toBe('q-ans');

    // 【answer】出队后，队首变为普通消息且记录流中卡片尚未落盘答复，此时恢复 blockedByCard=true 阻断普通任务
    expect(result.current.items.map((it) => it.id)).toEqual(['q-norm']);
    expect(result.current.blockedByCard).toBe(true);
  });

  it('故障熔断码（submit_view_drifted）阻断自动 drain，调用 resume() 调 POST /queue/resume 并解除挂起', async () => {
    const queueItems = [
      { id: 'q-1', text: '被熔断保护的排队任务', skills: [], attachments: 0, created_at: 1000 },
    ];
    let drainCalls = 0;
    let resumeCalls = 0;
    const fetchMock = vi.fn(async (url: string, init?: RequestInit) => {
      if (url.endsWith('/queue') && (!init || !init.method || init.method === 'GET')) {
        return {
          ok: true,
          status: 200,
          json: async () => ({
            sid: SID,
            items: queueItems,
            queue_rev: 2,
            queue_suspended: true,
            block_reason: 'submit_view_drifted',
            abort_epoch: 0,
          }),
        } as unknown as Response;
      }
      if (url.endsWith('/queue/resume') && init?.method === 'POST') {
        resumeCalls += 1;
        return {
          ok: true,
          status: 200,
          json: async () => ({
            sid: SID,
            items: queueItems,
            queue_rev: 3,
            queue_suspended: false,
            block_reason: null,
            abort_epoch: 0,
          }),
        } as unknown as Response;
      }
      if (url.endsWith('/queue/drain') && init?.method === 'POST') {
        drainCalls += 1;
        return {
          ok: true,
          status: 200,
          json: async () => ({
            injected: false,
            items: queueItems,
            queue_rev: 3,
            queue_suspended: false,
            block_reason: null,
          }),
        } as unknown as Response;
      }
      return { ok: true, status: 200, json: async () => ({}) } as unknown as Response;
    });
    vi.stubGlobal('fetch', fetchMock);

    const records = normalTurn(1, 10);
    const { result } = renderHook(() =>
      useSessionQueue(SID, {
        records,
        recordsSessionId: SID,
        running: false,
      })
    );

    await waitFor(() => expect(result.current.items).toHaveLength(1));
    expect(result.current.queueSuspended).toBe(true);
    expect(result.current.blockReason).toBe('submit_view_drifted');

    await act(async () => {
      vi.advanceTimersByTime(500);
    });
    expect(drainCalls).toBe(0);

    let resumed = false;
    await act(async () => {
      resumed = await result.current.resume();
    });
    expect(resumed).toBe(true);
    expect(resumeCalls).toBe(1);
    expect(result.current.queueSuspended).toBe(false);
    expect(result.current.blockReason).toBeNull();
  });
});
