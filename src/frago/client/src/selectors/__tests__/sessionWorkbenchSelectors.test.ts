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

  it('R3-C2 / R3-C5：P4 stalled_checkable 提供一键核对且核对中防重入，所有错误文案绝不暴露技术黑话', () => {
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

    // 所有错误码映射到双语大白话，严禁出现 HTTP 状态码或工程术语
    const codes = [
      'send_rejected',
      'session_not_found',
      'session_conflict',
      'server_unavailable',
      'network_error',
      'reconcile_unconfirmed',
      'queue_add_failed',
      'queue_delete_failed',
      'decision_submit_failed',
      'unknown_error',
    ] as const;
    for (const code of codes) {
      const text = mapIntentErrorCodeToCopy(i18n.t.bind(i18n), code);
      expect(text.length).toBeGreaterThan(4);
      expect(text).not.toMatch(/HTTP\s*\d+|queue_rev|inbox_rev|boot_id|ontology|watermark/i);
    }
  });
});
