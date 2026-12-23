/**
 * WP-3B 全栈性能与架构系统化迭代前端高价值回归套件（PM-RELEASE-20261223-ARCH-PERF-OVERHAUL-1）。
 *
 * 覆盖：
 * 1. L1 windowKind（partial_probe / hydrated_tail / full_tail）防 40 条浮窗与 120 条 L2 截断不补页；
 * 2. L2 双页签互不删 DB + 精细化订阅增量脏刷盘 + 水合保内存 optimistic 意图；
 * 3. SessionSyncEngine 在飞期新触发 followupPendingIds 尾部补跑 + 消费后端新字段 + 去重；
 * 4. 全站单一 isSessionRunningProjection 与唯一 extractHumanReplyText（含回调 + 【frago team】组合）；
 * 5. 六值 SessionOrigin 无标题正则误判 Cron + useForYou 失败态保留 rows；
 * 6. useSessionObserver 绝不吐裸 "500"；
 * 7. index.html 轻探针 /api/info + 单飞护栏静态断言；
 * 8. src/ontology/ 全目录 0 外部依赖静态隔离 + 跨栈 REST/WS 契约一致性断言。
 */

import indexHtmlRaw from '../../../index.html?raw';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, renderHook, waitFor } from '@testing-library/react';
import { getWebSocketClient, MessageType, type WebSocketMessage } from '@/api/websocket';
import { interruptSendSessionMessage } from '@/commands/sessionCommands';
import { resetInFlightRegistry } from '@/commands/inFlightRegistry';
import { humanReplyText } from '@/hooks/useDecisionCards';
import { forYouOf, useForYou } from '@/hooks/useForYou';
import { fetchObserverState } from '@/hooks/useSessionObserver';
import { useWorkbenchRecords, type WorkbenchRecord } from '@/hooks/useWorkbenchRecords';
import type { WorkbenchSession } from '@/hooks/useWorkbenchSessions';
import {
  SESSION_ORIGINS,
  countInFlightDispatches,
  extractHumanReplyText,
  isSessionRunningProjection,
  normalizeSessionOrigin,
} from '@/ontology/runtime';
import { SessionLedgerPersistence } from '@/services/sessionLedgerDb';
import { SessionSyncEngine } from '@/services/sessionSyncEngine';
import {
  classifyLedgerEntryRetention,
  createEmptyLedgerEntry,
  localDayKey,
  useSessionLedgerStore,
} from '@/stores/sessionLedgerStore';
import { sessionLifecycleOf, sessionOriginOf } from '@/components/sessionWorkbench/SessionItem';
import { resolveHeadLifecyclePill } from '@/components/sessionWorkbench/SessionWorkbenchPage';
import { isSessionWaitingDecision } from '@/utils/employeeModalQueue';
import * as apiModule from '@/api';

function makeRec(
  sid: string,
  seq: number,
  kind: WorkbenchRecord['kind'] = 'agent.say',
  payload: Record<string, unknown> = { text: `msg-${seq}` }
): WorkbenchRecord {
  return {
    id: `${sid}-r-${seq}`,
    session_id: sid,
    group_id: null,
    seq,
    ts: 1_700_000_000_000 + seq * 1000,
    kind,
    agent_path: [],
    payload,
    raw_available: true,
  };
}

function makeSession(over: Partial<WorkbenchSession> = {}): WorkbenchSession {
  return {
    session_id: 's-1',
    family: 'codex',
    title: '普通会话',
    directory: '/tmp/work',
    created_at: 1_700_000_000_000,
    last_active_at: 1_700_000_100_000,
    last_reply_at: 1_700_000_100_000,
    agent_paths: [],
    status: 'done',
    digest_done: null,
    digest_stuck: null,
    origin: 'human',
    parent_session_id: null,
    ...over,
  };
}

describe('WP-3B 回归 1 · L1 windowKind 防 40 条浮窗与 120 条 L2 截断不补页', () => {
  beforeEach(() => {
    useSessionLedgerStore.getState().reset();
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it('浮窗预拉 40 条标 partial_probe 后点开会话，仍自动补拉 200 条尾页升级为 full_tail，且后续 partial_probe 不得降级 full_tail', async () => {
    const sid = 'sess-modal-probe';
    const probe40 = Array.from({ length: 40 }, (_, i) =>
      makeRec(sid, 160 + i, 'tool.call', { tool_name: 'bash' })
    );
    const full200 = Array.from({ length: 200 }, (_, i) =>
      makeRec(sid, i, i % 4 === 0 ? 'agent.say' : 'tool.call', { text: `turn-${i}` })
    );

    const requestedUrls: string[] = [];
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        requestedUrls.push(url);
        if (url.includes('tail=true&limit=200')) {
          return new Response(JSON.stringify(full200), { status: 200 });
        }
        return new Response(JSON.stringify([]), { status: 200 });
      })
    );

    // 1) 模拟浮窗预拉 40 条写入 L1
    useSessionLedgerStore.getState().applyRecordsSnapshot(sid, probe40, {
      windowKind: 'partial_probe',
    });
    expect(useSessionLedgerStore.getState().sessionsById[sid].records.windowKind).toBe(
      'partial_probe'
    );

    // 2) 用户点开详情页：首帧零 loading 秒显 40 条，同时后台自动发起 tail=true&limit=200 升级为 full_tail
    const { result } = renderHook(() => useWorkbenchRecords(sid));
    expect(result.current.loading).toBe(false);
    expect(result.current.records).toHaveLength(40);

    await waitFor(() => {
      expect(result.current.records).toHaveLength(200);
    });
    expect(requestedUrls.some((u) => u.includes('tail=true&limit=200'))).toBe(true);
    expect(useSessionLedgerStore.getState().sessionsById[sid].records.windowKind).toBe('full_tail');

    // 3) 再次尝试用 40 条 partial_probe 写入：必须拒绝覆盖与降级
    const res = useSessionLedgerStore.getState().applyRecordsSnapshot(sid, probe40, {
      windowKind: 'partial_probe',
    });
    expect(res.accepted).toBe(false);
    expect(useSessionLedgerStore.getState().sessionsById[sid].records.items).toHaveLength(200);
    expect(useSessionLedgerStore.getState().sessionsById[sid].records.windowKind).toBe('full_tail');
  });

  it('L2 水合 120 条标 hydrated_tail 后打开会话，同样自动补拉完整 200 条尾页并升级为 full_tail', async () => {
    const sid = 'sess-hydrated-120';
    const hydrated120 = Array.from({ length: 120 }, (_, i) => makeRec(sid, 80 + i));
    const full200 = Array.from({ length: 200 }, (_, i) => makeRec(sid, i));

    const entry = createEmptyLedgerEntry(sid, 'boot-1', 1000);
    entry.records = {
      items: hydrated120,
      hasOlder: true,
      loaded: true,
      windowKind: 'hydrated_tail',
    };
    useSessionLedgerStore.getState().hydrateFromPersistence([entry], 'boot-1');
    expect(useSessionLedgerStore.getState().sessionsById[sid].records.windowKind).toBe(
      'hydrated_tail'
    );

    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      if (String(input).includes('tail=true&limit=200')) {
        return new Response(JSON.stringify(full200), { status: 200 });
      }
      return new Response(JSON.stringify([]), { status: 200 });
    });
    vi.stubGlobal('fetch', fetchMock);

    const { result } = renderHook(() => useWorkbenchRecords(sid));
    expect(result.current.loading).toBe(false);
    await waitFor(() => expect(result.current.records).toHaveLength(200));
    expect(useSessionLedgerStore.getState().sessionsById[sid].records.windowKind).toBe('full_tail');
  });
});

describe('WP-3B 回归 2 · L2 水合保 optimistic 意图与精细订阅增量脏刷盘', () => {
  beforeEach(() => {
    useSessionLedgerStore.getState().reset();
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.restoreAllMocks();
  });

  it('hydrateFromPersistence 按切片水标合并，绝不覆写首屏刚写入的内存 optimistic 意图与更高水标队列', () => {
    const sid = 'sess-hydrate-merge';
    const store = useSessionLedgerStore.getState();

    // 首屏用户先发起了一条在途发送意图并收到了 queue_rev=5
    store.addOptimisticIntent({
      clientIntentId: 'ci-fresh-in-mem',
      sessionId: sid,
      kind: 'outbound',
      text: '刚发出的新指令',
      lifecycleState: 'in_flight',
      baselineRecordMaxSeq: 10,
      createdAt: 5_000,
      updatedAt: 5_000,
    });
    store.applyQueueSnapshot(sid, {
      items: [{ id: 'q-new', text: '新队列项', skills: [], attachments: 0, created_at: 5_000 }],
      queueRev: 5,
      serverBootId: 'boot-1',
    });

    // 异步完成的 L2 冷水合带着旧 queue_rev=2、无新意图、但含历史尾部记录到达
    const persisted = createEmptyLedgerEntry(sid, 'boot-1', 3_000);
    persisted.watermark = {
      ...persisted.watermark,
      serverBootId: 'boot-1',
      queueRev: 2,
      recordMaxSeq: 10,
      lastSyncedAt: 9_999_999_999_999, // 即使持久化时间戳更大，也不能整条目覆盖内存
    };
    persisted.queue = {
      items: [{ id: 'q-old', text: '旧队列项', skills: [], attachments: 0, created_at: 2_000 }],
      queueSuspended: false,
      blockReason: null,
      effectiveBlockedByCard: false,
      headIsCardAnswer: false,
      loaded: true,
    };
    persisted.records = {
      items: [makeRec(sid, 10)],
      hasOlder: true,
      loaded: true,
      windowKind: 'hydrated_tail',
    };
    persisted.optimistic = [];

    store.hydrateFromPersistence([persisted], 'boot-1');

    const merged = useSessionLedgerStore.getState().sessionsById[sid];
    // 1) 内存 optimistic 意图 100% 保留
    expect(merged.optimistic.map((it) => it.clientIntentId)).toContain('ci-fresh-in-mem');
    // 2) 更高水标的权威队列 100% 保留（绝不回退至 q-old）
    expect(merged.queue.items.map((it) => it.id)).toEqual(['q-new']);
    expect(merged.watermark.queueRev).toBe(5);
    // 3) 内存尚缺的 records 切片顺利补齐且标记 hydrated_tail
    expect(merged.records.items).toHaveLength(1);
    expect(merged.records.windowKind).toBe('hydrated_tail');
  });

  it('SessionLedgerPersistence 订阅精细化：非持久化易变字段变动不触发刷盘，仅真实脏会话才触发', async () => {
    vi.useFakeTimers();
    const persistence = new SessionLedgerPersistence({
      scopeKey: 'origin:test-dirty',
      idbFactory: null,
    });
    const flushSpy = vi.spyOn(persistence, 'flushNow').mockResolvedValue(true);

    persistence.start();
    const store = useSessionLedgerStore.getState();

    // 高频非持久化状态变动：绝不触发 flushNow
    store.setTransportConnectivity({ wsConnected: false });
    store.setTransportConnectivity({ wsConnected: true });
    store.bumpDecisionInboxVersion();
    store.bumpSessionCallbackSignal('s-x');
    store.bumpSessionDispatchSignal('s-x');

    await vi.advanceTimersByTimeAsync(1_000);
    expect(flushSpy).not.toHaveBeenCalled();

    // 真实会话切片变化：500ms 后触发单次增量刷盘
    store.applyRuntimeSnapshot('s-dirty-1', { running: true });
    await vi.advanceTimersByTimeAsync(600);
    expect(flushSpy).toHaveBeenCalledTimes(1);

    persistence.stop();
  });
});

describe('WP-3B 回归 3 · SessionSyncEngine 在飞补跑、新字段消费与去重', () => {
  let wsHandlers: Map<string, Array<(msg: WebSocketMessage) => void>>;
  let engine: SessionSyncEngine;

  beforeEach(() => {
    useSessionLedgerStore.getState().reset();
    resetInFlightRegistry();
    wsHandlers = new Map();
    const ws = getWebSocketClient();
    vi.spyOn(ws, 'on').mockImplementation((type, handler) => {
      const list = wsHandlers.get(type) ?? [];
      list.push(handler);
      wsHandlers.set(type, list);
      return () => {
        wsHandlers.set(
          type,
          (wsHandlers.get(type) ?? []).filter((h) => h !== handler)
        );
      };
    });
    vi.spyOn(ws, 'onConnect').mockImplementation(() => () => {});
    vi.spyOn(ws, 'onDisconnect').mockImplementation(() => () => {});
    engine = new SessionSyncEngine();
  });

  afterEach(() => {
    engine.stop();
    resetInFlightRegistry();
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it('在飞期同会话再收新触发（如 SESSION_TURN_DONE）绝不吞单，批次结束后自动合并补跑 1 轮并消费新 runtime 字段', async () => {
    const sid = 'sess-inflight-followup';
    let callCount = 0;
    let releaseFirst!: () => void;

    const fetchMock = vi.fn(async () => {
      callCount += 1;
      if (callCount === 1) {
        await new Promise<void>((resolve) => {
          releaseFirst = resolve;
        });
        return new Response(
          JSON.stringify({
            server_boot_id: 'boot-1',
            server_time_ms: Date.now(),
            results: {
              [sid]: {
                unchanged: false,
                runtime: {
                  session_id: sid,
                  running: true,
                  need_decision: false,
                  has_running_worker: true,
                },
              },
            },
          }),
          { status: 200 }
        );
      }
      return new Response(
        JSON.stringify({
          server_boot_id: 'boot-1',
          server_time_ms: Date.now(),
          results: {
            [sid]: {
              unchanged: false,
              runtime: {
                session_id: sid,
                running: false,
                need_decision: true,
                has_running_worker: false,
              },
            },
          },
        }),
        { status: 200 }
      );
    });
    vi.stubGlobal('fetch', fetchMock);

    useSessionLedgerStore.getState().setActiveSession(sid);
    engine.start();

    // 1) 发起第一轮对账（挂起在飞）
    const p1 = engine.reconcileSessionIds([sid]);
    await waitFor(() => expect(callCount).toBe(1));

    // 2) 在飞期间连续两次收到 SESSION_TURN_DONE(done=true)：
    //    必须合并登记 followupPendingIds，且不额外递增 callbackSignal / dispatchSignal 造成风暴
    for (let i = 0; i < 2; i += 1) {
      for (const fn of wsHandlers.get(MessageType.SESSION_TURN_DONE) ?? []) {
        fn({
          type: MessageType.SESSION_TURN_DONE,
          timestamp: new Date().toISOString(),
          data: { session_id: sid, done: true },
        });
      }
    }
    expect(useSessionLedgerStore.getState().callbackSignalBySession[sid]).toBeUndefined();
    expect(useSessionLedgerStore.getState().dispatchSignalBySession[sid]).toBeUndefined();

    // 3) 释放第一轮在飞请求 → 自动紧接着补跑且仅补跑 1 轮（共 2 次），并落地最新 runtime 三字段
    releaseFirst();
    await p1;
    await waitFor(() => expect(callCount).toBe(2));

    const rt = useSessionLedgerStore.getState().sessionsById[sid].runtime;
    expect(rt.running).toBe(false);
    expect(rt.needDecision).toBe(true);
    expect(rt.hasRunningWorker).toBe(false);
  });

  it('WS session_queue_update 消费 effective_blocked_by_card/head_is_card_answer，POST /interrupt-send 消费 queue_rev', async () => {
    const sid = 'sess-ws-fields';
    engine.start();

    for (const fn of wsHandlers.get(MessageType.SESSION_QUEUE_UPDATE) ?? []) {
      fn({
        type: MessageType.SESSION_QUEUE_UPDATE,
        timestamp: new Date().toISOString(),
        data: {
          session_id: sid,
          items: [{ id: 'q-1', text: '【answer】A', skills: [], attachments: 0, created_at: 1000 }],
          queue_rev: 7,
          effective_blocked_by_card: false,
          head_is_card_answer: true,
          server_boot_id: 'boot-1',
        },
      });
    }

    const entryAfterWs = useSessionLedgerStore.getState().sessionsById[sid];
    expect(entryAfterWs.watermark.queueRev).toBe(7);
    expect(entryAfterWs.queue.effectiveBlockedByCard).toBe(false);
    expect(entryAfterWs.queue.headIsCardAnswer).toBe(true);

    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL) => {
        if (String(input).endsWith('/interrupt-send')) {
          return new Response(
            JSON.stringify({
              abort_epoch: 2,
              queue_rev: 9,
              queue_suspended: true,
              block_reason: 'queue_suspended',
              server_boot_id: 'boot-1',
            }),
            { status: 200 }
          );
        }
        return new Response(
          JSON.stringify({ server_boot_id: 'boot-1', server_time_ms: Date.now(), results: {} }),
          { status: 200 }
        );
      })
    );

    const res = await interruptSendSessionMessage({ sessionId: sid, text: '先停一下' });
    expect(res.ok).toBe(true);
    expect(useSessionLedgerStore.getState().sessionsById[sid].watermark.queueRev).toBe(9);
    expect(useSessionLedgerStore.getState().sessionsById[sid].watermark.abortEpoch).toBe(2);
  });
});

describe('WP-3B 回归 4 · 统一 running 口径、唯一 humanReplyText、六值 SessionOrigin 与异常处理', () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it('isSessionRunningProjection 统一处理 running_dispatch_count、后端权威 running 与终态/tool_aborted 冲突保护', () => {
    expect(isSessionRunningProjection({ status: 'done', running_dispatch_count: 1 })).toBe(true);
    expect(isSessionRunningProjection({ status: 'done', lifecycle_state: 'running' })).toBe(false);
    expect(isSessionRunningProjection({ status: 'error', lifecycle_state: 'running' })).toBe(false);
    expect(isSessionRunningProjection({ status: 'idle', lifecycle_state: 'running' })).toBe(true);
    expect(isSessionRunningProjection({ status: 'idle', lifecycle_state: 'queued' })).toBe(true);
    expect(isSessionRunningProjection({ status: 'idle', lifecycle_state: 'completed' })).toBe(false);
    expect(
      isSessionRunningProjection({
        status: 'idle',
        lifecycle_state: 'running',
        tool_aborted: true,
      })
    ).toBe(false);
    expect(isSessionRunningProjection({ status: 'done', running: true })).toBe(true);
    expect(isSessionRunningProjection({ status: 'running', running: false })).toBe(false);
    expect(isSessionRunningProjection({ status: 'error', inFlight: true })).toBe(true);
  });

  it('useDecisionCards.humanReplyText 与 ontology/runtime.extractHumanReplyText 完全同源，正确处理回调 + 【frago team】组合', () => {
    expect(humanReplyText).toBe(extractHumanReplyText);

    const pureCb = makeRec('s-1', 1, 'user.say', {
      text: '<frago-async-callback job_id="j1">完成</frago-async-callback>',
    });
    expect(extractHumanReplyText(pureCb)).toBeNull();

    const cbPlusTeam = makeRec('s-1', 2, 'user.say', {
      text: '<frago-async-callback job_id="j1">完成</frago-async-callback>\n【frago team】请帮我看一眼',
    });
    expect(extractHumanReplyText(cbPlusTeam)).toBeNull();

    const cbPlusHuman = makeRec('s-1', 3, 'user.say', {
      text: '<frago-async-callback job_id="j1">完成</frago-async-callback>\n同意方案 A',
    });
    expect(extractHumanReplyText(cbPlusHuman)).toBe('同意方案 A');

    const nestedBatchPlusTeam = makeRec('s-1', 4, 'user.say', {
      text:
        '<frago-employee id="dev">岗位</frago-employee>\n' +
        '<frago-async-callbacks count="1"><frago-async-callback job_id="j2">ok</frago-async-callback></frago-async-callbacks>\n' +
        '【frago team】继续',
    });
    expect(extractHumanReplyText(nestedBatchPlusTeam)).toBeNull();
  });

  it('六值 SessionOrigin 废除标题正则猜 Cron，且 forYouOf 放行 human/terminal/web/channel', () => {
    expect([...SESSION_ORIGINS]).toEqual([
      'human',
      'terminal',
      'web',
      'worker',
      'schedule',
      'channel',
      'unknown',
    ]);
    expect(normalizeSessionOrigin('channel')).toBe('channel');
    expect(normalizeSessionOrigin('schedule')).toBe('schedule');
    expect(normalizeSessionOrigin('terminal')).toBe('terminal');
    expect(normalizeSessionOrigin('web')).toBe('web');

    // 普通会话标题含 "schedule" / "定时任务" / "paired session" / "hook"，绝不被误标为 Cron/Pair/Hook
    expect(
      sessionOriginOf(makeSession({ origin: 'human', title: '讨论 schedule 模块架构与定时任务排期' }))
    ).toBe('human');
    expect(
      sessionOriginOf(makeSession({ origin: 'terminal', title: 'paired session debug hook' }))
    ).toBe('human');
    // 只有服务端权威标 origin='schedule'（或 schedule_id/local_ops）才归 schedule
    expect(sessionOriginOf(makeSession({ origin: 'schedule', title: '日常巡检' }))).toBe(
      'schedule'
    );

    const row = {
      name: 'frago-agent-s-1',
      session_id: 's-1',
      client_alive: true,
      awaiting_input: true,
      last_stop_at: new Date().toISOString(),
      closing_text: '请确认下一步',
      stop_reason: null,
    };
    expect(forYouOf(makeSession({ origin: 'terminal' }), row, undefined)).not.toBeNull();
    expect(forYouOf(makeSession({ origin: 'web' }), row, undefined)).not.toBeNull();
    expect(forYouOf(makeSession({ origin: 'channel' }), row, undefined)).not.toBeNull();
    expect(forYouOf(makeSession({ origin: 'schedule' }), row, undefined)).toBeNull();
    expect(forYouOf(makeSession({ origin: 'worker' }), row, undefined)).toBeNull();
  });

  it('useForYou 接口失败时保留上次有效 rows 并返回可重试 error，绝不清空伪装成零待处理空态', async () => {
    const waitingRow = {
      name: 'frago-agent-s-1',
      session_id: 's-1',
      client_alive: true,
      awaiting_input: true,
      last_stop_at: new Date().toISOString(),
      closing_text: '等你拍板',
      stop_reason: null,
    };
    const spy = vi
      .spyOn(apiModule, 'getTmuxWaiting')
      .mockResolvedValueOnce({ sessions: [waitingRow] })
      .mockRejectedValueOnce(new Error('503'));

    const sessions = [makeSession({ session_id: 's-1', origin: 'human' })];
    const { result } = renderHook(() => useForYou(sessions, () => undefined));

    await waitFor(() => expect(result.current.rows).toHaveLength(1));
    expect(result.current.error).toBeNull();
    expect(result.current.count).toBe(1);

    await act(async () => {
      result.current.refresh();
    });
    await waitFor(() => expect(result.current.error).toBeTruthy());
    // 关键断言：上次成功 rows 被保留，不伪装成空态
    expect(result.current.rows).toHaveLength(1);
    expect(result.current.count).toBe(1);
    expect(spy).toHaveBeenCalledTimes(2);
  });

  it('useSessionObserver 接口返回 500 时抛大白话错误，绝不吐裸数字 "500"', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => new Response('Internal Server Error', { status: 500 }))
    );

    let thrown = '';
    try {
      await fetchObserverState('s-500');
    } catch (e) {
      thrown = e instanceof Error ? e.message : String(e);
    }
    expect(thrown).not.toBe('500');
    expect(thrown).not.toMatch(/^\d{3}$/);
    expect(thrown.length).toBeGreaterThan(4);
  });
});

describe('WP-3B 回归 5 · 静态架构与契约守卫（index.html / ontology 0 外部依赖 / WS 词表）', () => {
  it('index.html 冷启动探针切为 /api/info 并具备单飞护栏，严禁轮询重接口 /api/status', () => {
    expect(indexHtmlRaw).toContain("fetch('/api/info')");
    expect(indexHtmlRaw).not.toContain("fetch('/api/status')");
    expect(indexHtmlRaw).toContain('probeInFlight');
  });

  it('src/ontology/ 下全部非测试源文件严格 0 外部/React/Zustand/DOM/网络导入', () => {
    const ontologySources = import.meta.glob<string>('../../ontology/*.ts', {
      query: '?raw',
      import: 'default',
      eager: true,
    });
    const entries = Object.entries(ontologySources).filter(([p]) => !p.endsWith('.test.ts'));
    expect(entries.length).toBeGreaterThanOrEqual(2);

    const forbiddenImportRe =
      /from\s+['"](react|zustand|@\/stores|@\/hooks|@\/components|@\/api|@\/services|@\/commands)/g;
    for (const [filePath, content] of entries) {
      expect(content.match(forbiddenImportRe), filePath).toBeNull();
      expect(content, filePath).not.toMatch(/\b(indexedDB|window\.|document\.|fetch\()\b/);
    }
  });

  it('WebSocket MessageType 清理不存在的 DATA_CLAUDE_USAGE 并补齐后端 11 个真实事件常量', () => {
    expect('DATA_CLAUDE_USAGE' in MessageType).toBe(false);
    expect(MessageType.AGENT_TEXT_DELTA).toBe('agent_text_delta');
    expect(MessageType.AGENT_TOOL_EXECUTING).toBe('agent_tool_executing');
    expect(MessageType.AGENT_TOOL_RESULT).toBe('agent_tool_result');
    expect(MessageType.AGENT_SESSION_STATUS).toBe('agent_session_status');
    expect(MessageType.AGENT_SESSION_RESOLVED).toBe('agent_session_resolved');
    expect(MessageType.AGENT_USER_MESSAGE).toBe('agent_user_message');
    expect(MessageType.INIT_PROGRESS).toBe('init_progress');
    expect(MessageType.INIT_STEP_COMPLETE).toBe('init_step_complete');
    expect(MessageType.INIT_ERROR).toBe('init_error');
    expect(MessageType.DATA_TASKS).toBe('data_tasks');
    expect(MessageType.DATA_DASHBOARD).toBe('data_dashboard');
  });

  it('localDayKey 工具输出有效 YYYY-MM-DD', () => {
    expect(localDayKey(Date.now())).toMatch(/^\d{4}-\d{2}-\d{2}$/);
  });
});

describe('WP-3B 回归 6 · P0 #2 跨端对齐：delivering / awaiting_delivery_count 不污染 running 且不压制 Tier 2 / Tier 3', () => {
  beforeEach(() => {
    useSessionLedgerStore.getState().reset();
  });

  it('场景 1：done + need_decision + callback_queued/callback_inbox + running_dispatch_count=0 时归 Tier 2 等待拍板，绝不判 Running/Busy', () => {
    const waitingWithDelivering = makeSession({
      session_id: 'core_qa_dec_tier2',
      status: 'done',
      lifecycle_state: 'awaiting_input',
      need_decision: true,
      has_running_worker: false,
      running_worker_count: 0,
      running_collab_count: 0,
      running_dispatch_count: 0,
      callback_queued: true,
      callback_inbox: {
        count: 1,
        blocked_reason: 'blocked_by_card',
        inbox_rev: 2,
        items: [
          {
            job_id: 'disp-delivering-1',
            kind: 'employee',
            mode: 'ask',
            target_session_id: 'core_qa_worker_done',
            target_name: 'core_qa_worker_done',
            employee_id: 'frago-developer',
            task_summary: '已完工待回传',
            exit_code: 0,
            delivery_state: 'queued',
            worker_finished_at: '2026-12-24T01:30:00Z',
            updated_at: '2026-12-24T01:30:00Z',
          },
        ],
      },
    });

    expect(isSessionRunningProjection(waitingWithDelivering)).toBe(false);
    expect(sessionLifecycleOf(waitingWithDelivering)).toEqual({
      key: 'waiting',
      label: 'Waiting decision',
    });
    expect(isSessionWaitingDecision(waitingWithDelivering)).toBe(true);
    expect(
      resolveHeadLifecyclePill({
        selected: waitingWithDelivering,
        sessionRunning: false,
        isToolAborted: false,
        hasForYou: false,
        hasDecisionCard: true,
      })
    ).not.toBe('running');

    // 同步进 L3 账本后，runtime.running 与 runtime.hasRunningWorker 均保持 false
    useSessionLedgerStore.getState().applySessionListSummaries([waitingWithDelivering]);
    const entry = useSessionLedgerStore.getState().sessionsById['core_qa_dec_tier2'];
    expect(entry).toBeDefined();
    expect(entry.runtime.running).toBe(false);
    expect(entry.runtime.hasRunningWorker).toBe(false);
    expect(entry.runtime.needDecision).toBe(true);
    expect(entry.runtime.callbackQueued).toBe(true);
    expect(entry.inbox.count).toBe(1);

    // 对照：确有执行中派发（running_dispatch_count=1）时仍准确投影为 Running
    expect(
      isSessionRunningProjection({
        ...waitingWithDelivering,
        running_dispatch_count: 1,
      })
    ).toBe(true);
  });

  it('场景 2：done + need_decision=false + callback_queued=true + running_dispatch_count=0 时归 Tier 3 Callback queued，不被 Running 遮蔽', () => {
    const callbackOnly = makeSession({
      session_id: 'core_qa_cb_tier3',
      status: 'done',
      lifecycle_state: 'completed',
      need_decision: false,
      has_running_worker: false,
      running_worker_count: 0,
      running_collab_count: 0,
      running_dispatch_count: 0,
      callback_queued: true,
      callback_inbox: {
        count: 1,
        blocked_reason: null,
        inbox_rev: 1,
        items: [],
      },
    });

    expect(isSessionRunningProjection(callbackOnly)).toBe(false);
    expect(sessionLifecycleOf(callbackOnly)).toEqual({
      key: 'callback',
      label: 'Callback queued',
    });
    expect(isSessionWaitingDecision(callbackOnly)).toBe(false);
  });

  it('场景 3：applyDispatchesSnapshot 收到 active_count=0/awaiting_delivery_count=1 或仅 awaiting_callback_delivery 时绝不污染 running 与 hasRunningWorker', () => {
    const sid = 'core_qa_disp_delivery_only';
    const store = useSessionLedgerStore.getState();

    // 预置已停稳待拍板会话
    store.applyRuntimeSnapshot(sid, {
      running: false,
      hasRunningWorker: false,
      needDecision: true,
      callbackQueued: true,
    });

    // 3a) 显式传入 active_count=0, awaiting_delivery_count=1
    const res1 = store.applyDispatchesSnapshot(sid, {
      dispatch_rev: 2,
      serverBootId: 'boot-p0-2',
      active_count: 0,
      awaiting_delivery_count: 1,
      items: [],
    });
    expect(res1.accepted).toBe(true);

    const entry1 = useSessionLedgerStore.getState().sessionsById[sid];
    expect(entry1.runtime.running).toBe(false);
    expect(entry1.runtime.hasRunningWorker).toBe(false);
    expect(entry1.dispatches.active_count).toBe(0);
    expect(entry1.dispatches.awaiting_delivery_count).toBe(1);
    expect(countInFlightDispatches(entry1.dispatches)).toBe(0);

    // 3b) 收到真实后端 /dispatches 返回的仅 awaiting_callback_delivery 切片（active_count=1, awaiting_delivery_count=1）
    const res2 = store.applyDispatchesSnapshot(sid, {
      dispatch_rev: 3,
      serverBootId: 'boot-p0-2',
      active_count: 1,
      awaiting_delivery_count: 1,
      items: [
        {
          job_id: 'disp-deliv-only',
          caller_session_id: sid,
          target_session_id: 'child-done',
          session_jump_ready: true,
          kind: 'employee',
          mode: 'ask',
          harness: 'coreagent',
          state: 'awaiting_callback_delivery',
          awaiting_callback: true,
          delivery_state: 'queued',
        },
      ],
    });
    expect(res2.accepted).toBe(true);

    const entry2 = useSessionLedgerStore.getState().sessionsById[sid];
    expect(entry2.runtime.running).toBe(false);
    expect(entry2.runtime.hasRunningWorker).toBe(false);
    expect(entry2.dispatches.active_count).toBe(1);
    expect(entry2.dispatches.awaiting_delivery_count).toBe(1);
    expect(countInFlightDispatches(entry2.dispatches)).toBe(0);

    // 即使跨日且无 runtime.running/needDecision/callbackQueued，仅 awaiting_delivery_count=1 仍经 inboxCount 获 pinned_active 保活
    const oldEntry = createEmptyLedgerEntry('core_qa_old_delivery', 'boot-p0-2', 1_700_000_000_000);
    oldEntry.dayKey = '2026-12-01';
    oldEntry.runtime = { sessionId: 'core_qa_old_delivery', running: false, hasRunningWorker: false };
    oldEntry.dispatches = {
      ...oldEntry.dispatches,
      active_count: 0,
      awaiting_delivery_count: 1,
      loaded: true,
    };
    expect(classifyLedgerEntryRetention(oldEntry, null, '2026-12-24')).toBe('pinned_active');

    // 对照：混有 1 条真实运行中 + 1 条待回传时，countInFlightDispatches 精确返回 1
    expect(countInFlightDispatches({ active_count: 2, awaiting_delivery_count: 1 })).toBe(1);
  });
});
