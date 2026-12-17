/**
 * Rev.3 Gate 2/4 · L2 全局唯一实时推送、多标签页协同与对账引擎（SessionSyncEngine）单测。
 */

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { getWebSocketClient, MessageType, type WebSocketMessage } from '@/api/websocket';
import { inFlightRegistry, resetInFlightRegistry } from '@/commands/inFlightRegistry';
import { STALLED_SOFT_THRESHOLD_MS, getIntentLifecycleState } from '@/ontology/runtime';
import { SessionSyncEngine } from '@/services/sessionSyncEngine';
import { useSessionLedgerStore } from '@/stores/sessionLedgerStore';

describe('Rev.3 · SessionSyncEngine 全局唯一 WS 与存活锁感知对账引擎', () => {
  let wsHandlers: Map<string, Array<(msg: WebSocketMessage) => void>>;
  let connectHandlers: Array<() => void>;
  let disconnectHandlers: Array<() => void>;
  let engine: SessionSyncEngine;

  beforeEach(() => {
    vi.useFakeTimers();
    useSessionLedgerStore.getState().reset();
    resetInFlightRegistry();
    wsHandlers = new Map();
    connectHandlers = [];
    disconnectHandlers = [];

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
    vi.spyOn(ws, 'onDisconnect').mockImplementation((handler) => {
      disconnectHandlers.push(handler);
      return () => {
        disconnectHandlers = disconnectHandlers.filter((h) => h !== handler);
      };
    });

    engine = new SessionSyncEngine();
  });

  afterEach(() => {
    engine.stop();
    resetInFlightRegistry();
    vi.useRealTimers();
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it('T1：WS CONNECTED 更换 server_boot_id 触发对账；SESSION_RECORDS_APPEND 按 session_id 精准隔离写入', async () => {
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
    store.setActiveSession('child-1dfc');
    store.applyRecordsSnapshot(
      'child-1dfc',
      [
        {
          id: 'child-r1',
          session_id: 'child-1dfc',
          group_id: null,
          seq: 1,
          ts: 1000,
          kind: 'user.say',
          agent_path: [],
          payload: { text: '子会话' },
          raw_available: false,
        },
      ],
      { reset: true }
    );
    store.applyQueueSnapshot('sid-1', {
      items: [{ id: 'q-old', text: '旧项', skills: [], attachments: 0, created_at: 1000 }],
      queueRev: 4,
      serverBootId: 'boot-v1',
    });

    engine.start();

    // 活跃父会话的 WS 推送严禁串入当前激活的子会话
    for (const fn of wsHandlers.get(MessageType.SESSION_RECORDS_APPEND) ?? []) {
      fn({
        type: MessageType.SESSION_RECORDS_APPEND,
        timestamp: new Date().toISOString(),
        data: {
          session_id: 'child-1dfc',
          records: [
            {
              id: 'parent-r99',
              session_id: 'parent-e693',
              group_id: null,
              seq: 99,
              ts: 2000,
              kind: 'agent.say',
              agent_path: [],
              payload: { text: '父会话输出' },
              raw_available: false,
            },
          ],
        },
      });
    }
    expect(
      useSessionLedgerStore.getState().sessionsById['child-1dfc'].records.items.map((r) => r.id)
    ).toEqual(['child-r1']);

    // 收到同 boot_id 下更低 queue_rev=2 的 WS 推送：应被单调闸门忽略
    for (const fn of wsHandlers.get(MessageType.SESSION_QUEUE_UPDATE) ?? []) {
      fn({
        type: MessageType.SESSION_QUEUE_UPDATE,
        timestamp: new Date().toISOString(),
        data: { session_id: 'sid-1', items: [], queue_rev: 2, server_boot_id: 'boot-v1' },
      });
    }
    expect(useSessionLedgerStore.getState().sessionsById['sid-1'].queue.items).toHaveLength(1);

    // 收到新 boot_id 的 CONNECTED：自动触发对账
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

  it('T2：WS 断连/重连同步更新 wsConnected，重连按优先级分片对账（35 场 -> 30 + 5）', async () => {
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

    for (const cb of disconnectHandlers) cb();
    expect(useSessionLedgerStore.getState().wsConnected).toBe(false);

    for (const cb of connectHandlers) cb();
    expect(useSessionLedgerStore.getState().wsConnected).toBe(true);
    await vi.waitFor(() => expect(requestedBatches).toHaveLength(2));

    expect(requestedBatches[0]).toHaveLength(30);
    expect(requestedBatches[1]).toHaveLength(5);
    expect(requestedBatches[0][0]).toBe('s-active');
    expect(requestedBatches[0][1]).toBe('s-running');
  });

  it('T4/T5：慢后端挂起 30s（持有存活锁）零误报红条；达 45s 平稳转 stalled_checkable', async () => {
    const fetchMock = vi.fn(async () =>
      new Response(
        JSON.stringify({
          server_boot_id: 'boot-1',
          server_time_ms: Date.now(),
          results: { 's-slow': { unchanged: true } },
        }),
        { status: 200 }
      )
    );
    vi.stubGlobal('fetch', fetchMock);

    vi.setSystemTime(100_000);
    const store = useSessionLedgerStore.getState();
    store.applyQueueSnapshot('s-slow', { items: [], queueRev: 1 });
    engine.start();

    // 纯空闲态：推进 15s 发 0 次请求
    await vi.advanceTimersByTimeAsync(15_000);
    expect(fetchMock).toHaveBeenCalledTimes(0);

    // 发起慢后端请求并持有存活锁
    const startedAt = Date.now();
    store.addOptimisticIntent({
      clientIntentId: 'ci-alive-slow',
      sessionId: 's-slow',
      kind: 'decision_answer',
      text: '【answer】A · 先打样',
      lifecycleState: 'in_flight',
      baselineRecordMaxSeq: 0,
      createdAt: startedAt,
    });
    inFlightRegistry.register({
      clientIntentId: 'ci-alive-slow',
      sessionId: 's-slow',
      kind: 'decision_answer',
      startedAt,
    });

    // 挂起 30 秒：仍处于 in_flight，绝不误报失败或 stalled
    await vi.advanceTimersByTimeAsync(30_000);
    const at30s = useSessionLedgerStore.getState().sessionsById['s-slow'].optimistic[0];
    expect(getIntentLifecycleState(at30s)).toBe('in_flight');

    // 再推进 15 秒达到 45 秒软阈值：平稳转入 stalled_checkable，绝不清除草稿或擅判失败
    await vi.advanceTimersByTimeAsync(STALLED_SOFT_THRESHOLD_MS - 30_000 + 500);
    const at45s = useSessionLedgerStore.getState().sessionsById['s-slow'].optimistic[0];
    expect(getIntentLifecycleState(at45s)).toBe('stalled_checkable');
  });

  it('冷接续（无存活锁 orphaned 意图）：定时巡检走只读对账，证实服务端未收时才转 failed 并保留原文', async () => {
    const fetchMock = vi.fn(async () =>
      new Response(
        JSON.stringify({
          server_boot_id: 'boot-1',
          server_time_ms: Date.now(),
          results: { 's-cold': { unchanged: true } },
        }),
        { status: 200 }
      )
    );
    vi.stubGlobal('fetch', fetchMock);

    vi.setSystemTime(200_000);
    const store = useSessionLedgerStore.getState();
    // 模拟刷新恢复的在途意图（未在 inFlightRegistry 中注册存活锁）
    store.addOptimisticIntent({
      clientIntentId: 'ci-orphan-1',
      sessionId: 's-cold',
      kind: 'outbound',
      text: '刷新前发出的消息',
      lifecycleState: 'in_flight',
      createdAt: 195_000,
    });

    engine.start();
    await engine.runPeriodicSweep(200_000);

    const intent = useSessionLedgerStore.getState().sessionsById['s-cold'].optimistic[0];
    expect(getIntentLifecycleState(intent)).toBe('failed');
    expect(intent.errorCode).toBe('reconcile_unconfirmed');
    expect(intent.text).toBe('刷新前发出的消息');
  });

  it('P0-1 回归：后台对账 s-other 飞行中时，并发核对 s-1 严禁短路返 ok，必须串行排队真实查询 s-1', async () => {
    let releaseFirst!: () => void;
    const requestedSessionBatches: string[][] = [];

    const fetchMock = vi.fn(async (_input: RequestInfo | URL, init?: RequestInit) => {
      const body = JSON.parse(String(init?.body ?? '{}')) as {
        sessions: Array<{ session_id: string }>;
      };
      const sids = body.sessions.map((s) => s.session_id);
      requestedSessionBatches.push(sids);
      if (sids.includes('s-other')) {
        await new Promise<void>((resolve) => {
          releaseFirst = resolve;
        });
        return new Response(
          JSON.stringify({
            server_boot_id: 'boot-1',
            server_time_ms: Date.now(),
            results: { 's-other': { unchanged: true } },
          }),
          { status: 200 }
        );
      }
      // 模拟 s-1 的真实对账实际离线（503），验证并发请求不会误拿到虚假 'ok'
      return new Response('unavailable', { status: 503 });
    });
    vi.stubGlobal('fetch', fetchMock);

    const pBg = engine.reconcileSessionIdsWithStatus(['s-other']);
    const pCheck = engine.reconcileSessionIdsWithStatus(['s-1']);

    // 在第一批放行前，s-1 排队等待而不短路返 ok
    let checkResolved = false;
    void pCheck.then(() => {
      checkResolved = true;
    });
    await Promise.resolve();
    expect(checkResolved).toBe(false);

    releaseFirst();
    const [resBg, resCheck] = await Promise.all([pBg, pCheck]);
    expect(resBg).toBe('ok');
    expect(resCheck).toBe('offline');
    expect(requestedSessionBatches).toEqual([['s-other'], ['s-1']]);
  });

  it('阶段 1 · RECIPE_STATE_CHANGED 单调 recipe_rev 门禁过滤乱序事件，换 boot_id 后重置水标', () => {
    const received: Array<{ recipe: string; rev: number; boot: string | null }> = [];
    const unsub = engine.onRecipeStateChanged((ev) => {
      received.push({ recipe: ev.recipe, rev: ev.recipeRev, boot: ev.serverBootId });
    });
    engine.start();

    const emit = (payload: Record<string, unknown>) => {
      for (const fn of wsHandlers.get(MessageType.RECIPE_STATE_CHANGED) ?? []) {
        fn({
          type: MessageType.RECIPE_STATE_CHANGED,
          timestamp: new Date().toISOString(),
          data: payload,
        });
      }
    };

    emit({ recipe: 'frago_text_studio', slot: 'default', recipe_rev: 2, server_boot_id: 'boot-a' });
    // 同 boot_id 下更低/相同版本号必须被单调门禁丢弃
    emit({ recipe: 'frago_text_studio', slot: 'default', recipe_rev: 1, server_boot_id: 'boot-a' });
    emit({ recipe: 'frago_text_studio', slot: 'default', recipe_rev: 2, server_boot_id: 'boot-a' });
    // 同 boot_id 下更高版本号放行
    emit({ recipe: 'frago_text_studio', slot: 'default', recipe_rev: 3, server_boot_id: 'boot-a' });
    // 重启更换 server_boot_id 后水标重置，recipe_rev=1 应放行
    emit({ recipe: 'frago_text_studio', slot: 'default', recipe_rev: 1, server_boot_id: 'boot-b' });

    unsub();
    expect(received).toEqual([
      { recipe: 'frago_text_studio', rev: 2, boot: 'boot-a' },
      { recipe: 'frago_text_studio', rev: 3, boot: 'boot-a' },
      { recipe: 'frago_text_studio', rev: 1, boot: 'boot-b' },
    ]);
  });

  it('阶段 1 · RECIPE_APP_OPEN 优先交由会话浮层消费，未被消费时回退顶层配方页', () => {
    const handled: Array<{ name: string; sid?: string; resourceId?: string }> = [];
    const unsub = engine.onRecipeAppOpen((ev) => {
      if (ev.sourceSessionId) {
        handled.push({ name: ev.name, sid: ev.sourceSessionId, resourceId: ev.resourceId });
        return true;
      }
      return false;
    });
    engine.start();

    for (const fn of wsHandlers.get(MessageType.RECIPE_APP_OPEN) ?? []) {
      fn({
        type: MessageType.RECIPE_APP_OPEN,
        timestamp: new Date().toISOString(),
        data: {
          name: 'frago_text_studio',
          slot: 'default',
          source_session_id: 'sess-overlay-1',
          resource_id: 'doc-7',
        },
      });
    }

    unsub();
    expect(handled).toEqual([
      { name: 'frago_text_studio', sid: 'sess-overlay-1', resourceId: 'doc-7' },
    ]);
  });
});
