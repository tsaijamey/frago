/**
 * Rev.3 Gate 2/4 · L4 纯投影层与 Stability Gate 静默吸收门控单测（R3-C1 / R3-C2 / R3-C5）。
 */

import { beforeAll, describe, expect, it, vi } from 'vitest';
import i18n from '@/i18n';
import { createEmptyLedgerEntry } from '@/stores/sessionLedgerStore';
import {
  createStableWorkbenchNoticeSelector,
  selectOutboundEnvelopes,
} from '@/selectors/sessionWorkbenchSelectors';
import { mapIntentErrorCodeToCopy, resolveComposerNotice } from '@/utils/workbenchNoticeCopy';

beforeAll(async () => {
  await i18n.changeLanguage('zh');
});

describe('Rev.3 · L4 Stability Gate 与六级互斥提示槽位协同', () => {
  it('Stability Gate：后台心跳与重复帧下，语义等价时严格返回同一对象引用（===）', () => {
    const stableSelect = createStableWorkbenchNoticeSelector();
    const entry1 = createEmptyLedgerEntry('s-1', 'boot-1', 1000);
    const entry2 = { ...entry1, lastViewedAt: 2000 };

    const d1 = stableSelect({
      entry: entry1,
      wsConnected: true,
      wsReconciling: false,
      effectiveBlockedByCard: false,
    });
    const d2 = stableSelect({
      entry: entry2,
      wsConnected: true,
      wsReconciling: false,
      effectiveBlockedByCard: false,
    });
    expect(d1.state).toBe('idle');
    expect(d2).toBe(d1);

    // 切到 delivering 后，再收到无关心跳更新仍严格保持 ===
    const deliveringEntry1 = {
      ...entry1,
      optimistic: [
        {
          clientIntentId: 'ci-1',
          sessionId: 's-1',
          kind: 'outbound' as const,
          text: 'hello',
          lifecycleState: 'in_flight' as const,
          createdAt: 1000,
        },
      ],
    };
    const deliveringEntry2 = { ...deliveringEntry1, lastViewedAt: 5000 };

    const d3 = stableSelect({
      entry: deliveringEntry1,
      wsConnected: true,
      wsReconciling: false,
      effectiveBlockedByCard: false,
    });
    const d4 = stableSelect({
      entry: deliveringEntry2,
      wsConnected: true,
      wsReconciling: false,
      effectiveBlockedByCard: false,
    });
    expect(d3.state).toBe('delivering');
    expect(d3.composerSlot).toBe('none');
    expect(d4).toBe(d3);
  });

  it('R3-C1：P5 delivering 仅走发送信封，严禁在 ComposerNotice 叠出第二条文案，且不抢占 branchNotice', () => {
    const stableSelect = createStableWorkbenchNoticeSelector();
    const entry = {
      ...createEmptyLedgerEntry('s-1', 'boot-1', 1000),
      optimistic: [
        {
          clientIntentId: 'ci-live',
          sessionId: 's-1',
          kind: 'outbound' as const,
          text: '常规慢发送',
          lifecycleState: 'in_flight' as const,
          createdAt: 1000,
        },
      ],
    };
    expect(selectOutboundEnvelopes(entry)).toHaveLength(1);

    const decision = stableSelect({
      entry,
      wsConnected: true,
      wsReconciling: false,
      effectiveBlockedByCard: false,
    });
    const branchNotice = { text: '已在新会话处理：排查问题', actionLabel: '打开', onAction: vi.fn() };

    // 无 branchNotice 时 ComposerNotice 必须为 null（严禁叠加“发送中”）
    expect(
      resolveComposerNotice({ decision, branchNotice: null, t: i18n.t.bind(i18n) })
    ).toBeNull();
    // 有 branchNotice 时，常规 P5 delivering 绝不抢占分支提示
    expect(
      resolveComposerNotice({ decision, branchNotice, t: i18n.t.bind(i18n) })
    ).toBe(branchNotice);

    // P2 offline_reconciling 压过 branchNotice
    const offlineDecision = stableSelect({
      entry,
      wsConnected: false,
      wsReconciling: false,
      effectiveBlockedByCard: false,
    });
    const resolvedOffline = resolveComposerNotice({
      decision: offlineDecision,
      branchNotice,
      t: i18n.t.bind(i18n),
    });
    expect(resolvedOffline?.tone).toBe('plain');
    expect(resolvedOffline?.text).not.toBe(branchNotice.text);
  });

  it('R3-C2 / R3-C5：P4 stalled_checkable 提供一键核对且核对中防重入，所有错误文案绝不暴露技术黑话', async () => {
    const stableSelect = createStableWorkbenchNoticeSelector();
    const entry = {
      ...createEmptyLedgerEntry('s-1', 'boot-1', 1000),
      checkingStalled: false,
      optimistic: [
        {
          clientIntentId: 'ci-stall',
          sessionId: 's-1',
          kind: 'outbound' as const,
          text: '卡住的请求',
          lifecycleState: 'stalled_checkable' as const,
          createdAt: 1000,
        },
      ],
    };

    const onCheck = vi.fn();
    const dReady = stableSelect({
      entry,
      wsConnected: true,
      wsReconciling: false,
      effectiveBlockedByCard: false,
    });
    const nReady = resolveComposerNotice({
      decision: dReady,
      branchNotice: null,
      t: i18n.t.bind(i18n),
      onCheckStalled: onCheck,
    });
    expect(nReady?.tone).toBe('plain');
    expect(nReady?.actionLabel).toBe('核对状态');
    expect(nReady?.onAction).toBe(onCheck);

    // 核对中防重入：onAction 置空
    const dChecking = stableSelect({
      entry: { ...entry, checkingStalled: true },
      wsConnected: true,
      wsReconciling: false,
      effectiveBlockedByCard: false,
    });
    const nChecking = resolveComposerNotice({
      decision: dChecking,
      branchNotice: null,
      t: i18n.t.bind(i18n),
      onCheckStalled: onCheck,
    });
    expect(nChecking?.actionLabel).toBe('核对中…');
    expect(nChecking?.onAction).toBeUndefined();

    // 所有错误码映射到双语大白话，严禁出现 HTTP 状态码、内部英文错误码或重复前缀
    const codes = [
      'send_rejected',
      'session_not_found',
      'session_conflict',
      'session_busy',
      'terminal_view_drifted',
      'submit_unconfirmed',
      'session_record_missing',
      'startup_auth_or_trust_blocked',
      'startup_process_exited',
      'startup_onboarding_required',
      'startup_modal_blocked',
      'startup_single_writer_locked',
      'startup_quota_or_billing_blocked',
      'startup_not_ready',
      'kernel_unavailable',
      'server_unavailable',
      'network_error',
      'reconcile_unconfirmed',
      'queue_add_failed',
      'queue_delete_failed',
      'queue_resume_failed',
      'decision_submit_failed',
      'unknown_error',
    ] as const;
    const forbiddenRe =
      /HTTP\s*\d+|\b(?:409|500|503)\b|queue_rev|inbox_rev|boot_id|ontology|watermark|session_busy|terminal_view_drifted|submit_unconfirmed|session_record_missing|startup_auth_or_trust_blocked|startup_process_exited|startup_onboarding_required|startup_modal_blocked|startup_single_writer_locked|startup_quota_or_billing_blocked|startup_not_ready|kernel_unavailable|submit_view_drifted|error_kind|block_reason|reason_code/i;

    for (const lang of ['zh', 'en'] as const) {
      await i18n.changeLanguage(lang);
      const unknownCopy = mapIntentErrorCodeToCopy(i18n.t.bind(i18n), 'unknown_error');
      for (const code of codes) {
        const text = mapIntentErrorCodeToCopy(i18n.t.bind(i18n), code);
        expect(text.length).toBeGreaterThan(4);
        expect(text).not.toMatch(forbiddenRe);
        // 对齐 sendFailed 模板，不重复「没发出去：」/「Didn't go out:」前缀
        expect(text).not.toMatch(/^(没发出去：|Didn't go out:)/);
        if (code !== 'unknown_error') {
          expect(text).not.toBe(unknownCopy);
        }
      }
      // 视图偏离直发错误文案严禁混入队列熔断恢复话术
      const driftedCopy = mapIntentErrorCodeToCopy(i18n.t.bind(i18n), 'terminal_view_drifted');
      expect(driftedCopy).not.toMatch(/恢复队列|撤销队首|Resume Queue|cancel the first queued/i);
    }

    // 精确核对 PM-RELEASE-20261225-COLD-START-RESUME-2 审定三组中英文受控文案
    await i18n.changeLanguage('zh');
    expect(mapIntentErrorCodeToCopy(i18n.t.bind(i18n), 'session_record_missing')).toBe(
      '原会话记录已不存在或无法读取，已保留输入内容，请新建任务继续'
    );
    expect(mapIntentErrorCodeToCopy(i18n.t.bind(i18n), 'startup_auth_or_trust_blocked')).toBe(
      '代理需要先完成登录授权或确认目录信任，已保留输入内容，完成授权后再试'
    );
    expect(mapIntentErrorCodeToCopy(i18n.t.bind(i18n), 'startup_process_exited')).toBe(
      '代理进程启动后立即退出，已保留输入内容；请重试或查看服务日志后再试'
    );
    await i18n.changeLanguage('en');
    expect(mapIntentErrorCodeToCopy(i18n.t.bind(i18n), 'session_record_missing')).toBe(
      'The previous session record is no longer available. Your draft is preserved; please start a new task.'
    );
    expect(mapIntentErrorCodeToCopy(i18n.t.bind(i18n), 'startup_auth_or_trust_blocked')).toBe(
      'The agent needs sign-in or workspace trust confirmation. Your draft is preserved; retry after authorizing.'
    );
    expect(mapIntentErrorCodeToCopy(i18n.t.bind(i18n), 'startup_process_exited')).toBe(
      'The agent process exited right after startup. Your draft is preserved; retry or check service logs.'
    );
    await i18n.changeLanguage('zh');
  });

  it('PM-RELEASE-20261218-AGY-QUEUE-CIRCUIT-1-FE：故障熔断复用单一 ComposerNotice 渲染双语大白话与「恢复队列」动作，且失败映射 queue_resume_failed 优先承接', async () => {
    const stableSelect = createStableWorkbenchNoticeSelector();
    const idleDecision = stableSelect({
      entry: undefined,
      wsConnected: true,
      wsReconciling: false,
      effectiveBlockedByCard: false,
    });
    const onResume = vi.fn();

    await i18n.changeLanguage('zh');
    const driftedZh = resolveComposerNotice({
      decision: idleDecision,
      branchNotice: null,
      t: i18n.t.bind(i18n),
      queueCircuitBreakerReason: 'submit_view_drifted',
      onResumeQueue: onResume,
    });
    expect(driftedZh?.tone).toBe('error');
    expect(driftedZh?.text).toBe(
      '当前终端画面切到了列表分栏，已暂停自动投递以免误操作。可点击右侧恢复重试，或在下方撤销队首消息。'
    );
    expect(driftedZh?.text).not.toContain('submit_view_drifted');
    expect(driftedZh?.actionLabel).toBe('恢复队列');
    expect(driftedZh?.onAction).toBe(onResume);

    const openZh = resolveComposerNotice({
      decision: idleDecision,
      branchNotice: null,
      t: i18n.t.bind(i18n),
      queueCircuitBreakerReason: 'queue_retry_circuit_open',
      onResumeQueue: onResume,
    });
    expect(openZh?.tone).toBe('error');
    expect(openZh?.text).toBe(
      '队首消息连续投递未成功，队列已自动暂停保护。可点击右侧恢复重试，或在下方撤销该消息以继续后续队列。'
    );
    expect(openZh?.text).not.toContain('queue_retry_circuit_open');
    expect(openZh?.actionLabel).toBe('恢复队列');

    // 恢复中防重入：按钮置空
    const resumingZh = resolveComposerNotice({
      decision: idleDecision,
      branchNotice: null,
      t: i18n.t.bind(i18n),
      queueCircuitBreakerReason: 'submit_view_drifted',
      queueResuming: true,
      onResumeQueue: onResume,
    });
    expect(resumingZh?.actionLabel).toBe('恢复中…');
    expect(resumingZh?.onAction).toBeUndefined();

    // 英文词表逐字核验
    await i18n.changeLanguage('en');
    const driftedEn = resolveComposerNotice({
      decision: idleDecision,
      branchNotice: null,
      t: i18n.t.bind(i18n),
      queueCircuitBreakerReason: 'submit_view_drifted',
      onResumeQueue: onResume,
    });
    expect(driftedEn?.text).toBe(
      'The terminal view drifted away from the conversation. Auto-delivery is paused for safety. Click Resume Queue to retry, or cancel the first queued item below.'
    );
    expect(driftedEn?.actionLabel).toBe('Resume Queue');

    const openEn = resolveComposerNotice({
      decision: idleDecision,
      branchNotice: null,
      t: i18n.t.bind(i18n),
      queueCircuitBreakerReason: 'queue_retry_circuit_open',
      onResumeQueue: onResume,
    });
    expect(openEn?.text).toBe(
      'Delivery failed repeatedly for the first queued message, so the queue was paused for protection. Click Resume Queue to retry, or cancel the item below to continue.'
    );
    expect(openEn?.actionLabel).toBe('Resume Queue');
    expect(mapIntentErrorCodeToCopy(i18n.t.bind(i18n), 'queue_resume_failed')).not.toMatch(
      /HTTP\s*\d+|queue_resume_failed|queue_rev/i
    );

    // P1 failed（如恢复失败 queue_resume_failed）必须优先压过故障熔断常驻提示，让用户看到失败并可重试/关闭
    await i18n.changeLanguage('zh');
    const failedEntry = {
      ...createEmptyLedgerEntry('s-1', 'boot-1', 1000),
      optimistic: [
        {
          clientIntentId: 'res-fail-1',
          sessionId: 's-1',
          kind: 'queue_resume' as const,
          text: '',
          lifecycleState: 'failed' as const,
          errorCode: 'queue_resume_failed' as const,
          createdAt: 1000,
          updatedAt: 1100,
        },
      ],
    };
    const failedDecision = stableSelect({
      entry: failedEntry,
      wsConnected: true,
      wsReconciling: false,
      effectiveBlockedByCard: false,
    });
    const onRetry = vi.fn();
    const onDismiss = vi.fn();
    const failedNotice = resolveComposerNotice({
      decision: failedDecision,
      branchNotice: null,
      t: i18n.t.bind(i18n),
      queueCircuitBreakerReason: 'submit_view_drifted',
      onResumeQueue: onResume,
      onRetryFailed: onRetry,
      onDismissFailed: onDismiss,
    });
    expect(failedNotice?.tone).toBe('error');
    expect(failedNotice?.text).toBe('未能恢复队列投递，请稍后重试');
    expect(failedNotice?.actionLabel).toBe('重试');
    expect(failedNotice?.onAction).toBe(onRetry);
    expect(failedNotice?.onDismiss).toBe(onDismiss);
  });
});
