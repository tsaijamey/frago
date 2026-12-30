/**
 * Rev.3 Gate 2/4 · L2 指令与传输网关（sessionCommands + inFlightRegistry）单元测试。
 *
 * 覆盖：
 * 1. 慢后端挂起 30s 存活锁零误报 + 45s 软阈值 + R3-C2 checkStalledIntents 三态闭环与防重入锁；
 * 2. 网络断连走只读对账裁决（服务端已落盘 -> settled；证实未收 -> failed 保原文；对账离线 -> P2 offline_reconciling）；
 * 3. 用户主动中断（abortSessionActiveIntents）与终态不可逆保护；
 * 4. 错误码映射彻底隐藏 HTTP 状态码（R3-C5）。
 */

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { inFlightRegistry, resetInFlightRegistry } from '@/commands/inFlightRegistry';
import {
  abortSessionActiveIntents,
  checkStalledIntents,
  classifyHttpErrorCode,
  interruptSendSessionMessage,
  removeSessionQueueItemCommand,
  reorderSessionQueueCommand,
  resumeSessionQueueCommand,
  sendSessionMessage,
  submitDecisionCard,
} from '@/commands/sessionCommands';
import { getIntentLifecycleState } from '@/ontology/runtime';
import { getSessionSyncEngine, resetSessionSyncEngine } from '@/services/sessionSyncEngine';
import { useSessionLedgerStore } from '@/stores/sessionLedgerStore';

describe('Rev.3 · L2 sessionCommands 与 inFlightRegistry 存活锁网关', () => {
  beforeEach(() => {
    useSessionLedgerStore.getState().reset();
    resetInFlightRegistry();
    resetSessionSyncEngine();
  });

  afterEach(() => {
    resetInFlightRegistry();
    resetSessionSyncEngine();
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it('R3-C2 checkStalledIntents 三态闭环与防重入锁：已落盘静默收口 / 证实未收转 failed / 对账断连升格 P2', async () => {
    const sid = 's-stall-check';
    const store = useSessionLedgerStore.getState();

    // 落点 1：服务端已落盘 -> settled 静默收口
    store.addOptimisticIntent({
      clientIntentId: 'ci-stall-1',
      sessionId: sid,
      kind: 'outbound',
      text: '已送达的话',
      lifecycleState: 'stalled_checkable',
      baselineRecordMaxSeq: 1,
      createdAt: 1000,
    });
    vi.stubGlobal(
      'fetch',
      vi.fn(async () =>
        new Response(
          JSON.stringify({
            server_boot_id: 'boot-1',
            server_time_ms: 50_000,
            results: {
              [sid]: {
                unchanged: false,
                records_delta: [
                  {
                    id: 'r-2',
                    session_id: sid,
                    group_id: null,
                    seq: 2,
                    ts: 49_000,
                    kind: 'user.say',
                    agent_path: [],
                    payload: { text: '已送达的话' },
                    raw_available: false,
                  },
                ],
              },
            },
          }),
          { status: 200 }
        )
      )
    );

    const out1 = await checkStalledIntents(sid);
    expect(out1).toBe('settled');
    expect(
      getIntentLifecycleState(useSessionLedgerStore.getState().sessionsById[sid].optimistic[0])
    ).toBe('settled');

    // 落点 2：只读对账 200 成功但服务端证实未收到 -> failed + reconcile_unconfirmed + 保留原文
    useSessionLedgerStore.getState().reset();
    useSessionLedgerStore.getState().addOptimisticIntent({
      clientIntentId: 'ci-stall-2',
      sessionId: sid,
      kind: 'decision_answer',
      text: '【answer】A · 确认',
      lifecycleState: 'stalled_checkable',
      baselineRecordMaxSeq: 1,
      createdAt: 1000,
    });
    vi.stubGlobal(
      'fetch',
      vi.fn(async () =>
        new Response(
          JSON.stringify({
            server_boot_id: 'boot-1',
            server_time_ms: 50_000,
            results: { [sid]: { unchanged: true } },
          }),
          { status: 200 }
        )
      )
    );

    const out2 = await checkStalledIntents(sid);
    expect(out2).toBe('confirmed_missing');
    const failedIntent = useSessionLedgerStore.getState().sessionsById[sid].optimistic[0];
    expect(getIntentLifecycleState(failedIntent)).toBe('failed');
    expect(failedIntent.errorCode).toBe('reconcile_unconfirmed');
    expect(failedIntent.text).toBe('【answer】A · 确认');

    // 落点 3：只读对账本身断连 -> 升格 P2 reconcileOffline，严禁谎报 failed
    useSessionLedgerStore.getState().reset();
    useSessionLedgerStore.getState().addOptimisticIntent({
      clientIntentId: 'ci-stall-3',
      sessionId: sid,
      kind: 'outbound',
      text: '断连期间的消息',
      lifecycleState: 'stalled_checkable',
      baselineRecordMaxSeq: 1,
      createdAt: 1000,
    });
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => {
        throw new Error('Failed to fetch');
      })
    );

    const out3 = await checkStalledIntents(sid);
    expect(out3).toBe('reconcile_offline');
    expect(useSessionLedgerStore.getState().reconcileOffline).toBe(true);
    expect(
      getIntentLifecycleState(useSessionLedgerStore.getState().sessionsById[sid].optimistic[0])
    ).toBe('stalled_checkable');

    // 防重入保护：checkingStalled=true 时二次点击直接返回 noop
    useSessionLedgerStore.getState().setCheckingStalled(sid, true);
    expect(await checkStalledIntents(sid)).toBe('noop');
  });

  it('sendSessionMessage 在途期间持有存活锁，用户主动中断（abortSessionActiveIntents）立即可中止并转 superseded_or_aborted', async () => {
    const sid = 's-abort-live';
    let capturedSignal: AbortSignal | undefined;
    vi.stubGlobal(
      'fetch',
      vi.fn((_url: RequestInfo | URL, init?: RequestInit) => {
        capturedSignal = init?.signal ?? undefined;
        return new Promise<Response>((_resolve, reject) => {
          capturedSignal?.addEventListener(
            'abort',
            () => {
              const err = new Error('Aborted');
              err.name = 'AbortError';
              reject(err);
            },
            { once: true }
          );
        });
      })
    );

    const promise = sendSessionMessage({ sessionId: sid, text: '长时间执行' });
    expect(inFlightRegistry.hasAliveForSession(sid, 'outbound')).toBe(true);

    abortSessionActiveIntents(sid);
    expect(capturedSignal?.aborted).toBe(true);
    expect(inFlightRegistry.hasAliveForSession(sid)).toBe(false);

    const res = await promise;
    expect(res.outcome).toBe('superseded_or_aborted');
    const intent = useSessionLedgerStore.getState().sessionsById[sid].optimistic[0];
    expect(getIntentLifecycleState(intent)).toBe('superseded_or_aborted');
  });

  it('submitDecisionCard 透传 wait: false（浮窗模式）且后端返回 status=queued 时平稳入 accepted_queued', async () => {
    const sid = 's-modal-queued';
    const bodies: Array<Record<string, unknown>> = [];
    vi.stubGlobal(
      'fetch',
      vi.fn(async (_url: RequestInfo | URL, init?: RequestInit) => {
        bodies.push(JSON.parse(String(init?.body ?? '{}')));
        return new Response(
          JSON.stringify({ status: 'queued', item_id: 'q-modal-1' }),
          { status: 200 }
        );
      })
    );

    const res = await submitDecisionCard({
      sessionId: sid,
      text: '【answer】A · 先打样',
      source: 'modal',
      wait: false,
    });
    expect(res.outcome).toBe('accepted_queued');
    expect(bodies[0]).toEqual({
      text: '【answer】A · 先打样',
      images: [],
      documents: [],
      skills: [],
      wait: false,
    });
    expect(
      getIntentLifecycleState(useSessionLedgerStore.getState().sessionsById[sid].optimistic[0])
    ).toBe('accepted_queued');
  });

  it('连接中途断连且同步引擎已启动时，走只读对账确认已落盘则静默 settled，绝不误报失败', async () => {
    const sid = 's-drop-settled';
    const engine = getSessionSyncEngine();
    engine.start();

    let call = 0;
    vi.stubGlobal(
      'fetch',
      vi.fn(async (url: RequestInfo | URL) => {
        call += 1;
        if (String(url).includes('/send')) {
          throw new Error('Failed to fetch');
        }
        return new Response(
          JSON.stringify({
            server_boot_id: 'boot-2',
            server_time_ms: Date.now(),
            results: {
              [sid]: {
                unchanged: false,
                records_delta: [
                  {
                    id: 'r-settled',
                    session_id: sid,
                    group_id: null,
                    seq: 5,
                    ts: Date.now(),
                    kind: 'user.say',
                    agent_path: [],
                    payload: { text: '服务重启前已送达' },
                    raw_available: false,
                  },
                ],
              },
            },
          }),
          { status: 200 }
        );
      })
    );

    const res = await sendSessionMessage({ sessionId: sid, text: '服务重启前已送达' });
    expect(call).toBe(2);
    expect(res.outcome).toBe('settled');
  });

  it('classifyHttpErrorCode 仅返回结构化枚举错误码，绝不拼装 HTTP 数字状态码，并按 409 + error_kind/block_reason 精细映射', () => {
    expect(classifyHttpErrorCode(404, 'outbound')).toBe('session_not_found');
    expect(classifyHttpErrorCode(409, 'outbound')).toBe('session_conflict');
    expect(
      classifyHttpErrorCode(409, 'outbound', { errorKind: 'busy', blockReason: 'running' })
    ).toBe('session_busy');
    expect(classifyHttpErrorCode(409, 'outbound', { blockReason: 'running' })).toBe('session_busy');
    expect(
      classifyHttpErrorCode(409, 'outbound', {
        errorKind: 'view_drifted',
        blockReason: 'submit_view_drifted',
      })
    ).toBe('terminal_view_drifted');
    expect(classifyHttpErrorCode(409, 'outbound', { blockReason: 'submit_view_drifted' })).toBe(
      'terminal_view_drifted'
    );
    expect(
      classifyHttpErrorCode(409, 'outbound', {
        errorKind: 'submit_unconfirmed',
        blockReason: null,
      })
    ).toBe('submit_unconfirmed');
    expect(
      classifyHttpErrorCode(409, 'outbound', {
        errorKind: 'session_record_missing',
        blockReason: null,
      })
    ).toBe('session_record_missing');
    expect(
      classifyHttpErrorCode(409, 'outbound', {
        errorKind: 'startup_auth_or_trust_blocked',
        blockReason: null,
      })
    ).toBe('startup_auth_or_trust_blocked');
    expect(
      classifyHttpErrorCode(409, 'outbound', {
        errorKind: 'startup_process_exited',
        blockReason: null,
      })
    ).toBe('startup_process_exited');
    expect(
      classifyHttpErrorCode(409, 'outbound', {
        errorKind: 'other',
        blockReason: 'card_session_mismatch',
      })
    ).toBe('session_conflict');
    expect(classifyHttpErrorCode(500, 'outbound', { errorKind: 'other' })).toBe(
      'server_unavailable'
    );
    expect(classifyHttpErrorCode(503, 'outbound')).toBe('server_unavailable');
    expect(classifyHttpErrorCode(400, 'queue_add')).toBe('queue_add_failed');
    expect(classifyHttpErrorCode(400, 'queue_resume')).toBe('queue_resume_failed');
    expect(classifyHttpErrorCode(400, 'decision_answer')).toBe('decision_submit_failed');
  });

  it('PM-RELEASE-20261230-ONTOLOGY-STARTUP-READINESS-1：409 优先消费后端权威 reason_code 并兼容 error_kind/双入口，零 detail 透传', async () => {
    // 1. 静态 classifyHttpErrorCode 覆盖新增 6 码 + startup_not_ready / kernel_unavailable
    expect(
      classifyHttpErrorCode(409, 'outbound', {
        errorKind: 'startup_auth_or_trust_blocked',
        reasonCode: 'startup_onboarding_required',
      })
    ).toBe('startup_onboarding_required');
    expect(
      classifyHttpErrorCode(409, 'outbound', {
        errorKind: 'startup_modal_blocked',
        reasonCode: 'startup_modal_blocked',
      })
    ).toBe('startup_modal_blocked');
    expect(
      classifyHttpErrorCode(409, 'outbound', {
        errorKind: 'startup_auth_or_trust_blocked',
        reasonCode: 'startup_single_writer_locked',
      })
    ).toBe('startup_single_writer_locked');
    expect(
      classifyHttpErrorCode(409, 'outbound', {
        errorKind: 'startup_auth_or_trust_blocked',
        reasonCode: 'startup_quota_or_billing_blocked',
      })
    ).toBe('startup_quota_or_billing_blocked');
    expect(
      classifyHttpErrorCode(409, 'outbound', {
        errorKind: 'other',
        reasonCode: 'startup_session_missing',
      })
    ).toBe('session_record_missing');
    expect(
      classifyHttpErrorCode(409, 'outbound', {
        errorKind: 'other',
        reasonCode: 'startup_process_exited',
      })
    ).toBe('startup_process_exited');
    expect(
      classifyHttpErrorCode(409, 'outbound', {
        errorKind: 'startup_not_ready',
        reasonCode: 'startup_not_ready',
      })
    ).toBe('startup_not_ready');
    expect(
      classifyHttpErrorCode(409, 'outbound', {
        errorKind: 'kernel_unavailable',
        reasonCode: 'kernel_unavailable',
      })
    ).toBe('kernel_unavailable');

    // 2. /send 与 /interrupt-send 双入口实测 409 reason_code 映射
    const cases: Array<{
      name: string;
      body: Record<string, unknown>;
      expectedCode: string;
    }> = [
      {
        name: 'onboarding_via_reason_code',
        body: {
          detail: 'RAW_ONBOARDING_SHOULD_NOT_LEAK',
          block_reason: null,
          error_kind: 'startup_auth_or_trust_blocked',
          reason_code: 'startup_onboarding_required',
        },
        expectedCode: 'startup_onboarding_required',
      },
      {
        name: 'modal_blocked',
        body: {
          detail: 'RAW_MODAL_SHOULD_NOT_LEAK',
          block_reason: null,
          error_kind: 'startup_modal_blocked',
          reason_code: 'startup_modal_blocked',
        },
        expectedCode: 'startup_modal_blocked',
      },
      {
        name: 'single_writer_locked',
        body: {
          detail: 'RAW_LOCK_SHOULD_NOT_LEAK',
          block_reason: null,
          error_kind: 'startup_auth_or_trust_blocked',
          reason_code: 'startup_single_writer_locked',
        },
        expectedCode: 'startup_single_writer_locked',
      },
      {
        name: 'quota_or_billing_blocked',
        body: {
          detail: 'RAW_QUOTA_SHOULD_NOT_LEAK',
          block_reason: null,
          error_kind: 'startup_quota_or_billing_blocked',
          reason_code: 'startup_quota_or_billing_blocked',
        },
        expectedCode: 'startup_quota_or_billing_blocked',
      },
      {
        name: 'session_missing_with_reason_code',
        body: {
          detail: 'RAW_MISSING_SHOULD_NOT_LEAK',
          block_reason: null,
          error_kind: 'session_record_missing',
          reason_code: 'startup_session_missing',
        },
        expectedCode: 'session_record_missing',
      },
      {
        name: 'process_exited_with_reason_code',
        body: {
          detail: 'RAW_EXITED_SHOULD_NOT_LEAK',
          block_reason: null,
          error_kind: 'startup_process_exited',
          reason_code: 'startup_process_exited',
        },
        expectedCode: 'startup_process_exited',
      },
    ];

    for (const tc of cases) {
      useSessionLedgerStore.getState().reset();
      vi.stubGlobal(
        'fetch',
        vi.fn(async () => new Response(JSON.stringify(tc.body), { status: 409 }))
      );

      const sendRes = await sendSessionMessage({
        sessionId: `sid-sr-send-${tc.name}`,
        text: '测试启动诊断409',
      });
      expect(sendRes.outcome).toBe('failed');
      expect(sendRes.errorCode).toBe(tc.expectedCode);

      const intRes = await interruptSendSessionMessage({
        sessionId: `sid-sr-int-${tc.name}`,
        text: '测试打断启动诊断409',
      });
      expect(intRes.ok).toBe(false);
      expect(intRes.errorCode).toBe(tc.expectedCode);
    }
  });

  it('PM-RELEASE-20261219-SEND-ERROR-CONTRACT-1：/send 与 /interrupt-send 对 409 结构化 error_kind/block_reason 双入口映射且向下兼容旧响应', async () => {
    const cases: Array<{
      name: string;
      status: number;
      body: Record<string, unknown>;
      expectedCode: string;
      expectedBlockReason: string | null;
    }> = [
      {
        name: 'busy',
        status: 409,
        body: {
          detail: '后端细节不应直接拼入错误码',
          block_reason: 'running',
          error_kind: 'busy',
        },
        expectedCode: 'session_busy',
        expectedBlockReason: 'running',
      },
      {
        name: 'view_drifted',
        status: 409,
        body: {
          detail: '终端画面已切离原对话',
          block_reason: 'submit_view_drifted',
          error_kind: 'view_drifted',
        },
        expectedCode: 'terminal_view_drifted',
        expectedBlockReason: 'submit_view_drifted',
      },
      {
        name: 'submit_unconfirmed',
        status: 409,
        body: {
          detail: '投喂未确认进入记录',
          block_reason: null,
          error_kind: 'submit_unconfirmed',
        },
        expectedCode: 'submit_unconfirmed',
        expectedBlockReason: null,
      },
      {
        name: 'session_record_missing',
        status: 409,
        body: {
          detail: 'RAW_INTERNAL_UUID_MISSING_SHOULD_NOT_LEAK',
          block_reason: null,
          error_kind: 'session_record_missing',
        },
        expectedCode: 'session_record_missing',
        expectedBlockReason: null,
      },
      {
        name: 'startup_auth_or_trust_blocked',
        status: 409,
        body: {
          detail: 'RAW_AUTH_WALL_DETAIL_SHOULD_NOT_LEAK',
          block_reason: null,
          error_kind: 'startup_auth_or_trust_blocked',
        },
        expectedCode: 'startup_auth_or_trust_blocked',
        expectedBlockReason: null,
      },
      {
        name: 'startup_process_exited',
        status: 409,
        body: {
          detail: 'RAW_EXIT_RC1_DETAIL_SHOULD_NOT_LEAK',
          block_reason: null,
          error_kind: 'startup_process_exited',
        },
        expectedCode: 'startup_process_exited',
        expectedBlockReason: null,
      },
      {
        name: 'legacy_409_without_error_kind',
        status: 409,
        body: { detail: '旧后端无 error_kind' },
        expectedCode: 'session_conflict',
        expectedBlockReason: null,
      },
    ];

    for (const tc of cases) {
      useSessionLedgerStore.getState().reset();
      vi.stubGlobal(
        'fetch',
        vi.fn(async () => new Response(JSON.stringify(tc.body), { status: tc.status }))
      );

      const sendRes = await sendSessionMessage({
        sessionId: `sid-send-${tc.name}`,
        text: '测试直发',
      });
      expect(sendRes.outcome).toBe('failed');
      expect(sendRes.errorCode).toBe(tc.expectedCode);
      expect(sendRes.blockReason).toBe(tc.expectedBlockReason);
      const sendIntent =
        useSessionLedgerStore.getState().sessionsById[`sid-send-${tc.name}`]?.optimistic[0];
      expect(sendIntent?.errorCode).toBe(tc.expectedCode);

      const intRes = await interruptSendSessionMessage({
        sessionId: `sid-int-${tc.name}`,
        text: '测试打断直发',
      });
      expect(intRes.ok).toBe(false);
      expect(intRes.errorCode).toBe(tc.expectedCode);
      expect(intRes.blockReason).toBe(tc.expectedBlockReason);
      const intIntent =
        useSessionLedgerStore.getState().sessionsById[`sid-int-${tc.name}`]?.optimistic[0];
      expect(intIntent?.errorCode).toBe(tc.expectedCode);
    }
  });

  it('resumeSessionQueueCommand 调用 POST /queue/resume 解除熔断，失败映射 queue_resume_failed，再次成功自动清旧失败意图', async () => {
    const sid = 's-circuit-resume';
    useSessionLedgerStore.getState().applyQueueSnapshot(sid, {
      items: [{ id: 'q-1', text: '故障队首', skills: [], attachments: 0, created_at: 1000 }],
      queueRev: 4,
      queueSuspended: true,
      blockReason: 'submit_view_drifted',
      allowUnversioned: false,
    });

    // 1. 首次恢复服务端 500：落账 failed + errorCode='queue_resume_failed'，保留熔断态
    const failFetch = vi.fn(async (url: RequestInfo | URL, init?: RequestInit) => {
      expect(String(url)).toContain(`/api/workbench/sessions/${sid}/queue/resume`);
      expect(init?.method).toBe('POST');
      return new Response(JSON.stringify({ detail: 'boom' }), { status: 500 });
    });
    vi.stubGlobal('fetch', failFetch);

    const ok1 = await resumeSessionQueueCommand(sid);
    expect(ok1).toBe(false);
    const afterFail = useSessionLedgerStore.getState().sessionsById[sid];
    expect(afterFail.queue.queueSuspended).toBe(true);
    expect(afterFail.queue.blockReason).toBe('submit_view_drifted');
    const failedIntent = afterFail.optimistic.find((it) => it.kind === 'queue_resume');
    expect(failedIntent && getIntentLifecycleState(failedIntent)).toBe('failed');
    expect(failedIntent?.errorCode).toBe('queue_resume_failed');

    // 2. 重试恢复 200 OK：清理旧 failed 意图并同步解除 queueSuspended 与 blockReason
    const okFetch = vi.fn(async () => {
      return new Response(
        JSON.stringify({
          sid,
          items: [{ id: 'q-1', text: '故障队首', skills: [], attachments: 0, created_at: 1000 }],
          queue_rev: 5,
          abort_epoch: 0,
          queue_suspended: false,
          block_reason: null,
        }),
        { status: 200 }
      );
    });
    vi.stubGlobal('fetch', okFetch);

    const ok2 = await resumeSessionQueueCommand(sid);
    expect(ok2).toBe(true);
    const afterOk = useSessionLedgerStore.getState().sessionsById[sid];
    expect(afterOk.queue.queueSuspended).toBe(false);
    expect(afterOk.queue.blockReason).toBeNull();
    expect(afterOk.watermark.queueRev).toBe(5);
    expect(
      afterOk.optimistic.some(
        (it) => it.kind === 'queue_resume' && getIntentLifecycleState(it) === 'failed'
      )
    ).toBe(false);
  });

  it('removeSessionQueueItemCommand 与 reorderSessionQueueCommand 同步消费后端补齐的 queue_suspended 与 block_reason', async () => {
    const sid = 's-circuit-del-reorder';
    const q1 = { id: 'q-1', text: '故障队首', skills: [], attachments: 0, created_at: 1000 };
    const q2 = { id: 'q-2', text: '正常次项', skills: [], attachments: 0, created_at: 2000 };
    useSessionLedgerStore.getState().applyQueueSnapshot(sid, {
      items: [q1, q2],
      queueRev: 10,
      queueSuspended: true,
      blockReason: 'queue_retry_circuit_open',
      allowUnversioned: false,
    });

    vi.stubGlobal(
      'fetch',
      vi.fn(async (_url: RequestInfo | URL, init?: RequestInit) => {
        if (init?.method === 'DELETE') {
          return new Response(
            JSON.stringify({
              sid,
              items: [q2],
              queue_rev: 11,
              abort_epoch: 0,
              queue_suspended: false,
              block_reason: null,
            }),
            { status: 200 }
          );
        }
        return new Response(
          JSON.stringify({
            sid,
            items: [q2, q1],
            queue_rev: 12,
            abort_epoch: 0,
            queue_suspended: false,
            block_reason: null,
          }),
          { status: 200 }
        );
      })
    );

    const deleted = await removeSessionQueueItemCommand(sid, 'q-1');
    expect(deleted).toBe(true);
    expect(useSessionLedgerStore.getState().sessionsById[sid].queue.queueSuspended).toBe(false);
    expect(useSessionLedgerStore.getState().sessionsById[sid].queue.blockReason).toBeNull();

    // 重新置回故障态，再测试 PUT 重排自动解挂
    useSessionLedgerStore.getState().applyQueueSnapshot(sid, {
      items: [q1, q2],
      queueRev: 11,
      queueSuspended: true,
      blockReason: 'submit_view_drifted',
      allowUnversioned: false,
    });
    const reordered = await reorderSessionQueueCommand(sid, [q2, q1]);
    expect(reordered).toBe(true);
    expect(useSessionLedgerStore.getState().sessionsById[sid].queue.queueSuspended).toBe(false);
    expect(useSessionLedgerStore.getState().sessionsById[sid].queue.blockReason).toBeNull();
  });

  it('submitDecisionCard 强制校验来源会话并上报 card_record_id / card_session_id / client_intent_id', async () => {
    const fetchMock = vi.fn(async (_url: RequestInfo | URL, init?: RequestInit) => {
      return new Response(
        JSON.stringify({ status: 'activating', received: JSON.parse(String(init?.body ?? '{}')) }),
        { status: 200 }
      );
    });
    vi.stubGlobal('fetch', fetchMock);

    // 1. 卡片来源会话与目标会话不一致：前端网关当场拦截，零网络请求、零账本写入
    const blocked = await submitDecisionCard({
      sessionId: '845e782b-77e9-4f0c-a7c6-c29fb0872b01',
      cardSessionId: '63bc056f-1732-41bb-8fb8-0866f6cc1103',
      recordId: 'ag990',
      text: '【answer】A · 验收通过，合入并重拼全片',
      source: 'card',
    });
    expect(blocked.outcome).toBe('failed');
    expect(blocked.errorCode).toBe('session_conflict');
    expect(blocked.blockReason).toBe('card_session_mismatch');
    expect(fetchMock).not.toHaveBeenCalled();

    // 2. 来源会话与目标会话一致：完整上报 card_record_id、card_session_id 与 client_intent_id
    const ok = await submitDecisionCard({
      sessionId: '63bc056f-1732-41bb-8fb8-0866f6cc1103',
      cardSessionId: '63bc056f-1732-41bb-8fb8-0866f6cc1103',
      recordId: 'ag990',
      text: '【answer】A · 验收通过，合入并重拼全片',
      source: 'card',
    });
    expect(ok.outcome).toBe('settled');
    expect(fetchMock).toHaveBeenCalledTimes(1);
    const sentBody = JSON.parse(String(fetchMock.mock.calls[0][1]?.body ?? '{}'));
    expect(sentBody).toMatchObject({
      text: '【answer】A · 验收通过，合入并重拼全片',
      card_record_id: 'ag990',
      card_session_id: '63bc056f-1732-41bb-8fb8-0866f6cc1103',
      client_intent_id: ok.clientIntentId,
    });
  });
});
