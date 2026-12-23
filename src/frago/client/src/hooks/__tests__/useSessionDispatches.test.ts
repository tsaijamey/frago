/**
 * useSessionDispatches 与 L2/L3 dispatch_rev 同步单测（PM-RELEASE-20261223-DISPATCH-CARD-AND-STATE-1）。
 * 覆盖：
 * 1. dispatch_rev 单调归约与 server_boot_id 重置；
 * 2. 快速切换会话防串台（过期在途请求绝不污染目标会话视图）；
 * 3. SessionSyncEngine 消费 SESSION_UPDATED(reason="dispatch_updated") 与 POST /reconcile dispatches 切片；
 * 4. 严禁监听 SESSION_RECORDS_APPEND 触发重拉风暴。
 */

import { act, renderHook, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { useSessionDispatches } from '@/hooks/useSessionDispatches';
import { useSessionLedgerStore } from '@/stores/sessionLedgerStore';
import { getSessionSyncEngine, resetSessionSyncEngine } from '@/services/sessionSyncEngine';
import { MessageType } from '@/api/websocket';
import type { SessionDispatchesResponse } from '@/types/api';

const fetchSessionDispatchesMock = vi.fn();
const stopSessionRunMock = vi.fn();
const wsHandlers = new Map<string, Set<(msg: { type: string; data?: Record<string, unknown> }) => void>>();

vi.mock('@/api/client', async () => {
  const actual = await vi.importActual<typeof import('@/api/client')>('@/api/client');
  return {
    ...actual,
    fetchSessionDispatches: (...args: unknown[]) => fetchSessionDispatchesMock(...args),
  };
});

vi.mock('@/hooks/useStopSessionRun', () => ({
  stopSessionRun: (...args: unknown[]) => stopSessionRunMock(...args),
}));

vi.mock('@/api/websocket', () => ({
  MessageType: {
    CONNECTED: 'connected',
    SESSION_RECORDS_APPEND: 'session_records_append',
    SESSION_QUEUE_UPDATE: 'session_queue_update',
    SESSION_TURN_DONE: 'session_turn_done',
    SESSION_UPDATED: 'session_updated',
    DECISION_INBOX_UPDATE: 'decision_inbox_update',
    RECIPE_APP_OPEN: 'recipe_app_open',
    RECIPE_STATE_CHANGED: 'recipe_state_changed',
    RECIPE_UI_ACTION: 'recipe_ui_action',
  },
  getWebSocketClient: () => ({
    on: (type: string, cb: (msg: { type: string; data?: Record<string, unknown> }) => void) => {
      let set = wsHandlers.get(type);
      if (!set) {
        set = new Set();
        wsHandlers.set(type, set);
      }
      set.add(cb);
      return () => {
        set?.delete(cb);
      };
    },
    onConnect: () => () => {},
    onDisconnect: () => () => {},
  }),
}));

function emitWs(type: string, data: Record<string, unknown>) {
  const set = wsHandlers.get(type);
  if (!set) return;
  for (const cb of set) {
    cb({ type, data });
  }
}

function mkDispatchResp(
  sid: string,
  rev: number,
  items: SessionDispatchesResponse['items'],
  bootId = 'boot-1'
): SessionDispatchesResponse {
  return {
    session_id: sid,
    server_boot_id: bootId,
    dispatch_rev: rev,
    active_count: items.filter((i) => i.awaiting_callback).length,
    awaiting_decision_count: items.filter((i) => i.state === 'awaiting_child_decision').length,
    stalled_count: items.filter((i) => i.state === 'stalled').length,
    awaiting_delivery_count: items.filter((i) => i.state === 'awaiting_callback_delivery').length,
    items,
  };
}

describe('useSessionDispatches & dispatch_rev 账本同步', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    wsHandlers.clear();
    useSessionLedgerStore.getState().reset();
    resetSessionSyncEngine();
  });

  afterEach(() => {
    resetSessionSyncEngine();
    vi.restoreAllMocks();
  });

  it('单调水标 dispatch_rev 拦截慢回包并在 server_boot_id 变更时重置', () => {
    const store = useSessionLedgerStore.getState();
    const r1 = store.applyDispatchesSnapshot('p-1', {
      dispatch_rev: 5,
      serverBootId: 'boot-A',
      items: [
        {
          job_id: 'disp-1',
          caller_session_id: 'p-1',
          target_session_id: 'c-1',
          session_jump_ready: true,
          kind: 'employee',
          mode: 'ask',
          harness: 'agy',
          state: 'running',
          awaiting_callback: true,
        },
      ],
    });
    expect(r1.accepted).toBe(true);
    expect(useSessionLedgerStore.getState().sessionsById['p-1'].watermark.dispatchRev).toBe(5);

    // 迟到的旧版本 rev=3 被拒绝
    const stale = store.applyDispatchesSnapshot('p-1', {
      dispatch_rev: 3,
      serverBootId: 'boot-A',
      items: [],
    });
    expect(stale.accepted).toBe(false);
    expect(useSessionLedgerStore.getState().sessionsById['p-1'].dispatches.items).toHaveLength(1);

    // server_boot_id 变更重置并接纳 rev=1
    const resetRes = store.applyDispatchesSnapshot('p-1', {
      dispatch_rev: 1,
      serverBootId: 'boot-B',
      items: [],
    });
    expect(resetRes.accepted).toBe(true);
    expect(resetRes.bootReset).toBe(true);
    expect(useSessionLedgerStore.getState().sessionsById['p-1'].watermark.dispatchRev).toBe(1);
    expect(useSessionLedgerStore.getState().sessionsById['p-1'].dispatches.active_count).toBe(0);
  });

  it('快速切会话防串台：旧会话慢回包绝不污染当前激活会话投影', async () => {
    let resolveA!: (val: SessionDispatchesResponse) => void;
    const promiseA = new Promise<SessionDispatchesResponse>((resolve) => {
      resolveA = resolve;
    });

    fetchSessionDispatchesMock.mockImplementation((sid: string) => {
      if (sid === 'sess-A') return promiseA;
      return Promise.resolve(
        mkDispatchResp('sess-B', 2, [
          {
            job_id: 'disp-B1',
            caller_session_id: 'sess-B',
            target_session_id: 'child-B1',
            launch_handle: null,
            session_jump_ready: true,
            kind: 'worker',
            mode: 'new',
            employee_id: null,
            employee_title: null,
            clone_label: null,
            clone_depth: null,
            target_turn_seq: 1,
            harness: 'codex',
            profile_id: null,
            profile_name: null,
            model: 'gpt-5.4',
            model_source: 'explicit',
            prompt_source: 'inline',
            prompt_file: null,
            user_prompt: 'B 的任务',
            task_summary: 'B 任务摘要',
            expects_callback: true,
            state: 'running',
            awaiting_callback: true,
            execution_outcome: null,
            wait_disposition: null,
            delivery_state: null,
            blocked_reason: null,
            report_file: null,
            cwd: null,
            caller_tool_call_id: null,
            created_at: '2026-12-23T02:00:00Z',
            claimed_at: null,
            execution_completed_at: null,
            callback_delivered_at: null,
            updated_at: '2026-12-23T02:00:01Z',
          },
        ])
      );
    });

    const { result, rerender } = renderHook(({ sid }) => useSessionDispatches(sid), {
      initialProps: { sid: 'sess-A' as string | null },
    });

    // 在 sess-A 还在飞时切到 sess-B
    rerender({ sid: 'sess-B' });

    await waitFor(() => {
      expect(result.current.dispatches.items.map((i) => i.job_id)).toEqual(['disp-B1']);
    });

    // 现在让 sess-A 的迟到响应落地（还夹带一条错乱 session_id 试探）
    await act(async () => {
      resolveA(
        mkDispatchResp('sess-A', 9, [
          {
            job_id: 'disp-A-late',
            caller_session_id: 'sess-A',
            target_session_id: 'child-A1',
            launch_handle: null,
            session_jump_ready: true,
            kind: 'employee',
            mode: 'ask',
            employee_id: 'frago-developer',
            employee_title: 'frago Developer',
            clone_label: null,
            clone_depth: null,
            target_turn_seq: 1,
            harness: 'agy',
            profile_id: null,
            profile_name: null,
            model: 'gemini-4-hydrogen-xhigh',
            model_source: 'role_default',
            prompt_source: 'inline',
            prompt_file: null,
            user_prompt: 'A 的迟到任务',
            task_summary: 'A 迟到摘要',
            expects_callback: true,
            state: 'running',
            awaiting_callback: true,
            execution_outcome: null,
            wait_disposition: null,
            delivery_state: null,
            blocked_reason: null,
            report_file: null,
            cwd: null,
            caller_tool_call_id: null,
            created_at: '2026-12-23T02:00:00Z',
            claimed_at: null,
            execution_completed_at: null,
            callback_delivered_at: null,
            updated_at: '2026-12-23T02:00:01Z',
          },
        ])
      );
      await promiseA;
    });

    // 当前视图仍严格只显示 sess-B 的派遣，零串台
    expect(result.current.dispatches.items.map((i) => i.job_id)).toEqual(['disp-B1']);
  });

  it('L2 SessionSyncEngine 仅由 dispatch_updated 推进信号，绝不响应 SESSION_RECORDS_APPEND', async () => {
    const engine = getSessionSyncEngine();
    engine.start();

    useSessionLedgerStore.getState().setActiveSession('sess-ws');
    fetchSessionDispatchesMock.mockResolvedValue(mkDispatchResp('sess-ws', 1, []));

    renderHook(() => useSessionDispatches('sess-ws'));
    await waitFor(() => expect(fetchSessionDispatchesMock).toHaveBeenCalledTimes(1));

    // 发送 SESSION_RECORDS_APPEND：严禁触发重拉
    act(() => {
      emitWs(MessageType.SESSION_RECORDS_APPEND, {
        session_id: 'sess-ws',
        records: [
          {
            id: 'r-stream-1',
            session_id: 'sess-ws',
            seq: 1,
            ts: Date.now(),
            kind: 'agent.say',
            agent_path: [],
            payload: { text: 'streaming token...' },
            raw_available: false,
            group_id: null,
          },
        ],
      });
    });
    await new Promise((r) => setTimeout(r, 380));
    expect(fetchSessionDispatchesMock).toHaveBeenCalledTimes(1);

    // 发送 SESSION_UPDATED(reason="dispatch_updated")：触发一次防抖后刷新
    fetchSessionDispatchesMock.mockResolvedValueOnce(
      mkDispatchResp('sess-ws', 2, [
        {
          job_id: 'disp-ws-1',
          caller_session_id: 'sess-ws',
          target_session_id: 'child-ws-1',
          launch_handle: null,
          session_jump_ready: true,
          kind: 'clone',
          mode: 'clone',
          employee_id: 'frago-frontend-developer',
          employee_title: 'frago 前端开发者',
          clone_label: '容器摸底',
          clone_depth: 1,
          target_turn_seq: 1,
          harness: 'codex',
          profile_id: null,
          profile_name: null,
          model: 'gpt-5.4',
          model_source: 'explicit',
          prompt_source: 'inline',
          prompt_file: null,
          user_prompt: '检查三容器',
          task_summary: '检查三容器',
          expects_callback: true,
          state: 'running',
          awaiting_callback: true,
          execution_outcome: null,
          wait_disposition: null,
          delivery_state: null,
          blocked_reason: null,
          report_file: null,
          cwd: null,
          caller_tool_call_id: null,
          created_at: '2026-12-23T02:10:00Z',
          claimed_at: null,
          execution_completed_at: null,
          callback_delivered_at: null,
          updated_at: '2026-12-23T02:10:01Z',
        },
      ])
    );

    act(() => {
      emitWs(MessageType.SESSION_UPDATED, {
        session_id: 'sess-ws',
        reason: 'dispatch_updated',
        job_id: 'disp-ws-1',
        dispatch_rev: 2,
        server_boot_id: 'boot-1',
      });
    });

    await waitFor(() => expect(fetchSessionDispatchesMock).toHaveBeenCalledTimes(2), {
      timeout: 1500,
    });
    expect(useSessionLedgerStore.getState().sessionsById['sess-ws'].dispatches.active_count).toBe(1);
  });

  it('POST /reconcile 请求携带 dispatch_rev 并归约返回 dispatches 切片', async () => {
    const fetchMock = vi.spyOn(globalThis, 'fetch').mockResolvedValueOnce(
      new Response(
        JSON.stringify({
          server_boot_id: 'boot-rec',
          server_time_ms: Date.now(),
          results: {
            'sess-rec': {
              dispatches: mkDispatchResp('sess-rec', 7, [
                {
                  job_id: 'disp-rec-1',
                  caller_session_id: 'sess-rec',
                  target_session_id: 'child-rec-1',
                  launch_handle: null,
                  session_jump_ready: true,
                  kind: 'employee',
                  mode: 'invoke',
                  employee_id: 'frago-developer',
                  employee_title: 'frago Developer',
                  clone_label: null,
                  clone_depth: null,
                  target_turn_seq: 1,
                  harness: 'agy',
                  profile_id: 'official',
                  profile_name: 'Antigravity Official',
                  model: 'gemini-4-hydrogen-xhigh',
                  model_source: 'role_default',
                  prompt_source: 'file',
                  prompt_file: '/Users/frago/.frago/data/task-rec.md',
                  user_prompt: '后端实现',
                  task_summary: '后端实现',
                  expects_callback: true,
                  state: 'awaiting_child_decision',
                  awaiting_callback: true,
                  execution_outcome: null,
                  wait_disposition: null,
                  delivery_state: null,
                  blocked_reason: 'decision_card',
                  report_file: null,
                  cwd: '/Users/frago/Repos/frago',
                  caller_tool_call_id: 'call_rec',
                  created_at: '2026-12-23T02:20:00Z',
                  claimed_at: '2026-12-23T02:20:04Z',
                  execution_completed_at: null,
                  callback_delivered_at: null,
                  updated_at: '2026-12-23T02:21:00Z',
                },
              ], 'boot-rec'),
            },
          },
        }),
        { status: 200, headers: { 'Content-Type': 'application/json' } }
      )
    );

    const engine = getSessionSyncEngine();
    useSessionLedgerStore.getState().setActiveSession('sess-rec');
    await engine.reconcileSessionIds(['sess-rec']);

    expect(fetchMock).toHaveBeenCalledTimes(1);
    const body = JSON.parse(String(fetchMock.mock.calls[0]?.[1]?.body));
    expect(body.sessions[0]).toMatchObject({
      session_id: 'sess-rec',
      dispatch_rev: 0,
    });

    const entry = useSessionLedgerStore.getState().sessionsById['sess-rec'];
    expect(entry.watermark.dispatchRev).toBe(7);
    expect(entry.dispatches.active_count).toBe(1);
    expect(entry.dispatches.awaiting_decision_count).toBe(1);
  });
});
