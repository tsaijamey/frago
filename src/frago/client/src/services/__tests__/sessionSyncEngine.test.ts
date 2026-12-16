/**
 * Phase 2 · 五道确定性对账同步引擎（SessionSyncEngine）单元测试。
 *
 * 覆盖：
 * - T1：WS CONNECTED server_boot_id 变更触发全量热集对账；SESSION_QUEUE_UPDATE 经单调闸门入账；
 * - T2：WS onConnect 断线重连触发超 30 场优先级分片（35 场 -> 30 + 5，活跃/运行中优先）；
 * - T3：visibilitychange -> visible 带 2s 防抖冷却；
 * - T4/T5：纯空闲会话 0 轮询请求；存在超时乐观项时自动巡检并触发定向对账。
 */

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { getWebSocketClient, MessageType, type WebSocketMessage } from '@/api/websocket';
import { SessionSyncEngine } from '@/services/sessionSyncEngine';
import { useSessionLedgerStore } from '@/stores/sessionLedgerStore';

describe('Phase 2 · SessionSyncEngine 五道对账引擎', () => {
  let wsHandlers: Map<string, Array<(msg: WebSocketMessage) => void>>;
  let connectHandlers: Array<() => void>;
  let engine: SessionSyncEngine;

  beforeEach(() => {
    vi.useFakeTimers();
    useSessionLedgerStore.getState().reset();
    wsHandlers = new Map();
    connectHandlers = [];

    const ws = getWebSocketClient();
    vi.spyOn(ws, 'on').mockImplementation((type, handler) => {
      const list = wsHandlers.get(type) ?? [];
      list.push(handler);
      wsHandlers.set(type, list);
      return () => {
        const cur = wsHandlers.get(type) ?? [];
        wsHandlers.set(
          type,
          cur.filter((h) => h !== handler)
        );
      };
    });
    vi.spyOn(ws, 'onConnect').mockImplementation((handler) => {
      connectHandlers.push(handler);
      return () => {
        connectHandlers = connectHandlers.filter((h) => h !== handler);
      };
    });

    engine = new SessionSyncEngine();
  });

  afterEach(() => {
    engine.stop();
    vi.useRealTimers();
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it('T1：WS CONNECTED 更换 server_boot_id 触发对账，SESSION_QUEUE_UPDATE 遵守单调闸门', async () => {
    const fetchMock = vi.fn(async () =>
      new Response(
        JSON.stringify({
          server_boot_id: 'boot-v2',
          server_time_ms: Date.now(),
          results: {
            'sid-1': {
              unchanged: false,
              watermark: {
                server_boot_id: 'boot-v2',
                turn_seq: 1,
                abort_epoch: 0,
                record_max_seq: 2,
                record_tail_id: 'r-2',
                queue_rev: 1,
                inbox_rev: 0,
              },
              queue: { items: [], queue_rev: 1 },
            },
          },
        }),
        { status: 200 }
      )
    );
    vi.stubGlobal('fetch', fetchMock);

    const store = useSessionLedgerStore.getState();
    store.setServerBootId('boot-v1');
    store.applyQueueSnapshot('sid-1', {
      items: [{ id: 'q-old', text: '旧项', skills: [], attachments: 0, created_at: 1000 }],
      queueRev: 4,
      serverBootId: 'boot-v1',
    });

    engine.start();

    // 1. 收到同 boot_id 下更低 queue_rev=2 的 WS 推送：应被单调闸门忽略
    for (const fn of wsHandlers.get(MessageType.SESSION_QUEUE_UPDATE) ?? []) {
      fn({
        type: MessageType.SESSION_QUEUE_UPDATE,
        timestamp: new Date().toISOString(),
        data: { session_id: 'sid-1', items: [], queue_rev: 2, server_boot_id: 'boot-v1' },
      });
    }
    expect(useSessionLedgerStore.getState().sessionsById['sid-1'].queue.items).toHaveLength(1);

    // 2. 收到新 boot_id 的 CONNECTED：自动触发 POST /api/workbench/sessions/reconcile 并清空旧队列
    for (const fn of wsHandlers.get(MessageType.CONNECTED) ?? []) {
      fn({
        type: MessageType.CONNECTED,
        timestamp: new Date().toISOString(),
        data: { server_boot_id: 'boot-v2' },
      });
    }
    await vi.waitFor(() => {
      expect(fetchMock).toHaveBeenCalledTimes(1);
      expect(useSessionLedgerStore.getState().sessionsById['sid-1'].queue.items).toEqual([]);
    });
    expect(useSessionLedgerStore.getState().serverBootId).toBe('boot-v2');
  });

  it('T2：WS onConnect 断线重连按优先级分片对账（35 场 -> 30 + 5，活跃与运行中优先）', async () => {
    const requestedBatches: string[][] = [];
    const fetchMock = vi.fn(async (_input: RequestInfo | URL, init?: RequestInit) => {
      const body = JSON.parse(String(init?.body ?? '{}')) as {
        sessions: Array<{ session_id: string }>;
      };
      requestedBatches.push(body.sessions.map((s) => s.session_id));
      const results: Record<string, { unchanged: boolean }> = {};
      for (const s of body.sessions) results[s.session_id] = { unchanged: true };
      return new Response(
        JSON.stringify({ server_boot_id: 'boot-1', server_time_ms: Date.now(), results }),
        { status: 200 }
      );
    });
    vi.stubGlobal('fetch', fetchMock);

    const store = useSessionLedgerStore.getState();
    for (let i = 0; i < 33; i += 1) {
      store.applyRuntimeSnapshot(`s-idle-${i}`, { running: false });
    }
    store.applyRuntimeSnapshot('s-running', { running: true });
    store.setActiveSession('s-active');

    engine.start();

    for (const cb of connectHandlers) cb();
    await vi.waitFor(() => expect(requestedBatches).toHaveLength(2));

    expect(requestedBatches[0]).toHaveLength(30);
    expect(requestedBatches[1]).toHaveLength(5);
    expect(requestedBatches[0][0]).toBe('s-active');
    expect(requestedBatches[0][1]).toBe('s-running');
  });

  it('T3：切回前台 visibilitychange 受 2s 防抖保护，冷却后再次对账', async () => {
    const fetchMock = vi.fn(async () =>
      new Response(
        JSON.stringify({
          server_boot_id: 'boot-1',
          server_time_ms: Date.now(),
          results: { 's-vis': { unchanged: true } },
        }),
        { status: 200 }
      )
    );
    vi.stubGlobal('fetch', fetchMock);

    useSessionLedgerStore.getState().setActiveSession('s-vis');
    engine.start();

    Object.defineProperty(document, 'visibilityState', {
      configurable: true,
      get: () => 'visible',
    });

    vi.setSystemTime(10_000);
    document.dispatchEvent(new Event('visibilitychange'));
    await vi.waitFor(() => {
      expect(fetchMock).toHaveBeenCalledTimes(1);
      expect(useSessionLedgerStore.getState().sessionsById['s-vis'].syncState).toBe('synced');
    });
    await Promise.resolve();

    // 500ms 内二次切回：防抖拦截
    vi.setSystemTime(10_500);
    document.dispatchEvent(new Event('visibilitychange'));
    await Promise.resolve();
    expect(fetchMock).toHaveBeenCalledTimes(1);

    // 超过 2000ms 后再次切回：放行对账
    vi.setSystemTime(12_500);
    document.dispatchEvent(new Event('visibilitychange'));
    await vi.waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2));
  });

  it('T4/T5：全空闲态 0 轮询；在途乐观意图满 5s 自动巡检回滚并触发定向对账', async () => {
    const fetchMock = vi.fn(async () =>
      new Response(
        JSON.stringify({
          server_boot_id: 'boot-1',
          server_time_ms: Date.now(),
          results: { 's-t5': { unchanged: true } },
        }),
        { status: 200 }
      )
    );
    vi.stubGlobal('fetch', fetchMock);

    const store = useSessionLedgerStore.getState();
    store.applyQueueSnapshot('s-t5', { items: [], queueRev: 1 });
    engine.start();

    // 1. 纯空闲态（queue=0, optimistic=0, syncState='synced'）：推进 15s 应发 0 次请求
    await vi.advanceTimersByTimeAsync(15_000);
    expect(fetchMock).toHaveBeenCalledTimes(0);

    // 2. 入账在途乐观意图，5s 后仍未确认 -> 定时巡检回滚并触发定向对账
    store.addOptimisticIntent({
      clientIntentId: 'opt-stuck-1',
      sessionId: 's-t5',
      kind: 'decision_answer',
      text: '【answer】A · 立即推进',
      createdAt: Date.now(),
    });

    await vi.advanceTimersByTimeAsync(5_100);
    await vi.waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1));
    expect(useSessionLedgerStore.getState().sessionsById['s-t5'].optimistic).toEqual([]);
    expect(useSessionLedgerStore.getState().sessionsById['s-t5'].rollbackNotice).toBeTruthy();
  });
});
