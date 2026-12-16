/**
 * Phase 2 Gate 1：前端本体公理自省测试（PM-RELEASE-20261216-SESSION-LEDGER-2）。
 */

import { describe, expect, it } from 'vitest';
import runtimeSource from '../runtime.ts?raw';
import {
  CLIENT_ONTOLOGY_SCHEMA,
  LEDGER_MAX_BYTES,
  LEDGER_MAX_RECORD_TAILS,
  LEDGER_MAX_SESSIONS,
  LEDGER_TOOL_RESULT_MAX_BYTES,
  OPTIMISTIC_TIMEOUT_MS,
  RECONCILE_MAX_BATCH_SESSIONS,
  applyAuthoritativeDelta,
  buildReconcileBatches,
  emptyWatermark,
  evictLedgerGc,
  reconcileCausalInvariant,
  sanitizeRecordForCache,
  submitOptimisticIntent,
  type LedgerGcCandidate,
  type MinimalRecordLike,
} from '../runtime';

describe('Phase 2 Gate 1 · 前端本体公理自省与零侵入隔离', () => {
  it('严格包含放行单批准的 3 个 +R 刚性对象、2 个 ~R 状态与 4 条动力学契约', () => {
    const rigidIds = CLIENT_ONTOLOGY_SCHEMA.domain_classes.RigidEntity.map((c) => c.class_id);
    const stateIds = CLIENT_ONTOLOGY_SCHEMA.domain_classes.QualityState.map((c) => c.class_id);
    const actionIds = CLIENT_ONTOLOGY_SCHEMA.kinetic_action_contracts.map((c) => c.action_id);

    expect(rigidIds).toEqual(['SessionProjection', 'OptimisticIntent', 'BrowserLedgerStore']);
    expect(stateIds).toEqual(['ProjectionSyncState', 'CacheRetentionState']);
    expect(actionIds).toEqual([
      'apply_authoritative_delta',
      'submit_optimistic_intent',
      'reconcile_causal_invariant',
      'evict_ledger_gc',
    ]);
    expect(CLIENT_ONTOLOGY_SCHEMA.domain_classes.RigidEntity.every((c) => c.rigidity === '+R')).toBe(
      true
    );
    expect(
      CLIENT_ONTOLOGY_SCHEMA.domain_classes.QualityState.every((c) => c.rigidity === '~R')
    ).toBe(true);
  });

  it('静态依赖检查：ontology/ 运行时零反向导入 React / Zustand / IndexedDB / 网络 / DOM', () => {
    const forbiddenImportRe =
      /from\s+['"](react|zustand|@\/stores|@\/hooks|@\/components|@\/api)/g;
    expect(runtimeSource.match(forbiddenImportRe)).toBeNull();
    expect(runtimeSource).not.toMatch(/\b(indexedDB|window\.|document\.|fetch\()\b/);
  });
});

describe('Phase 2 Gate 1 · 四条前端动力学纯函数契约', () => {
  it('契约 1 apply_authoritative_delta：拦截案例 A 慢 HTTP 回包（rev=1 < rev=2）并在 boot_id 变化时重置', () => {
    const wm0 = { ...emptyWatermark(), serverBootId: 'boot-1', queueRev: 0 };

    // 1) 0.97s 后 WS 先送达出队空队列 (queue_rev = 2)
    const afterWs = applyAuthoritativeDelta(wm0, [], {
      serverBootId: 'boot-1',
      nowMs: 1000,
      queue: { queueRev: 2, items: [] },
    });
    expect(afterWs.acceptedSlices).toContain('queue');
    expect(afterWs.watermark.queueRev).toBe(2);
    expect(afterWs.queue?.items).toEqual([]);

    // 2) 迟到的 POST /queue 回包 (queue_rev = 1, items = [#1]) 被单调闸门直接拦截丢弃
    const afterStaleHttp = applyAuthoritativeDelta(afterWs.watermark, [], {
      serverBootId: 'boot-1',
      nowMs: 1200,
      queue: {
        queueRev: 1,
        items: [{ id: 'q-stale', text: '停止监控', created_at: 900 }],
      },
    });
    expect(afterStaleHttp.rejectedSlices).toContain('queue');
    expect(afterStaleHttp.queue).toBeUndefined();
    expect(afterStaleHttp.watermark.queueRev).toBe(2);

    // 3) 8093 重启后 serverBootId 变为 boot-2：水标重置并接受新权威快照
    const afterRestart = applyAuthoritativeDelta(afterWs.watermark, [], {
      serverBootId: 'boot-2',
      nowMs: 2000,
      queue: { queueRev: 0, items: [] },
    });
    expect(afterRestart.bootReset).toBe(true);
    expect(afterRestart.acceptedSlices).toContain('queue');
    expect(afterRestart.watermark.serverBootId).toBe('boot-2');
    expect(afterRestart.watermark.queueRev).toBe(0);
  });

  it('契约 2 submit_optimistic_intent：隔离入账并在 5s 超时准确识别回滚条目', () => {
    const added = submitOptimisticIntent([], {
      type: 'add',
      intent: {
        clientIntentId: 'ci-1',
        sessionId: 's-1',
        kind: 'decision_answer',
        text: '【answer】A · 先打样',
        source: 'modal',
        createdAt: 10_000,
      },
    });
    expect(added.intents).toHaveLength(1);

    const notYet = submitOptimisticIntent(added.intents, {
      type: 'sweep_timeouts',
      nowMs: 10_000 + OPTIMISTIC_TIMEOUT_MS - 1,
    });
    expect(notYet.timedOut).toHaveLength(0);
    expect(notYet.intents).toHaveLength(1);

    const expired = submitOptimisticIntent(added.intents, {
      type: 'sweep_timeouts',
      nowMs: 10_000 + OPTIMISTIC_TIMEOUT_MS,
    });
    expect(expired.timedOut).toHaveLength(1);
    expect(expired.timedOut[0].text).toBe('【answer】A · 先打样');
    expect(expired.intents).toHaveLength(0);
  });

  it('契约 3 reconcile_causal_invariant：案例 A 丢 WS 帧时新 user.say 触发对账；案例 B 队首【answer】放行且锁卡', () => {
    // 案例 A：记录流已出现新 user.say，本地队列却仍挂着同条 #1
    const recordsA: MinimalRecordLike[] = [
      { id: 'r1', seq: 1, ts: 1000, kind: 'agent.say', agent_path: [], payload: { text: '已派发' } },
      {
        id: 'r2',
        seq: 2,
        ts: 2000,
        kind: 'user.say',
        agent_path: [],
        payload: { text: '停止监控，整理今天事务' },
      },
    ];
    const resA = reconcileCausalInvariant({
      records: recordsA,
      queueItems: [{ id: 'q-1', text: '停止监控，整理今天事务', created_at: 1500 }],
      optimisticIntents: [],
      hasPendingCard: false,
      lastObservedUserSeq: 0,
    });
    expect(resA.needsQueueReconcile).toBe(true);
    expect(resA.matchedQueueItemIds).toEqual(['q-1']);

    // 案例 B：末尾挂着未决决策卡，队列队首是【answer】
    const recordsB: MinimalRecordLike[] = [
      {
        id: 'c1',
        seq: 1,
        ts: 1000,
        kind: 'tool.result',
        agent_path: [],
        payload: { status: 'ok', body: '{"frago_ui_component":"decision-card"}' },
      },
      { id: 'c2', seq: 2, ts: 1100, kind: 'agent.say', agent_path: [], payload: { text: '请拍板' } },
    ];
    const resB = reconcileCausalInvariant({
      records: recordsB,
      queueItems: [{ id: 'q-ans', text: '【answer】A · 先打样', created_at: 2000 }],
      optimisticIntents: [],
      hasPendingCard: true,
      lastObservedUserSeq: 0,
    });
    expect(resB.headIsCardAnswer).toBe(true);
    expect(resB.effectiveBlockedByCard).toBe(false);
    expect(resB.unansweredHostIds).toEqual(['c1', 'c2']);
    expect(resB.pendingDecisionAnswer).toEqual({ text: '【answer】A · 先打样', at: 2000 });
  });

  it('契约 4 evict_ledger_gc、32KB 裁剪禁区与超 30 场优先级分片', () => {
    const mk = (id: string, over: Partial<LedgerGcCandidate> = {}): LedgerGcCandidate => ({
      sessionId: id,
      dayKey: '2026-12-16',
      viewedDayKey: null,
      lastViewedAt: 1000,
      running: false,
      hasRunningWorker: false,
      needDecision: false,
      queueCount: 0,
      inboxCount: 0,
      hasDraftOrOptimistic: false,
      isActiveSession: false,
      hasRecordTail: true,
      tailBytes: 1024,
      ...over,
    });

    const plan = evictLedgerGc(
      [
        mk('old-normal', { dayKey: '2026-12-15' }),
        mk('old-need-decision', { dayKey: '2026-12-15', needDecision: true }),
        mk('old-draft', { dayKey: '2026-12-15', hasDraftOrOptimistic: true }),
        mk('old-viewed-today', { dayKey: '2026-12-10', viewedDayKey: '2026-12-16' }),
        mk('today-big-old', { lastViewedAt: 100, tailBytes: 20 * 1024 * 1024 }),
        mk('today-big-new', { lastViewedAt: 900, tailBytes: 15 * 1024 * 1024 }),
      ],
      { todayKey: '2026-12-16', maxSessions: LEDGER_MAX_SESSIONS, maxRecordTails: LEDGER_MAX_RECORD_TAILS, maxTailBytes: LEDGER_MAX_BYTES }
    );
    expect(plan.deleteSessionIds).toEqual(['old-normal']);
    expect(plan.retentionBySession['old-need-decision']).toBe('pinned_active');
    expect(plan.retentionBySession['old-draft']).toBe('pinned_active');
    expect(plan.retentionBySession['old-viewed-today']).toBe('viewed_today');
    expect(plan.evictTailSessionIds).toEqual(['today-big-old']);

    // 32KB 裁剪禁区：普通工具输出裁剪，但 user.say / agent.say / decision-card 严禁裁剪
    const huge = 'X'.repeat(LEDGER_TOOL_RESULT_MAX_BYTES + 2048);
    const toolRec: MinimalRecordLike = {
      id: 't1',
      seq: 1,
      ts: 1,
      kind: 'tool.result',
      agent_path: [],
      payload: { body: huge },
    };
    const cardRec: MinimalRecordLike = {
      id: 'c1',
      seq: 2,
      ts: 2,
      kind: 'tool.result',
      agent_path: [],
      payload: { body: `{"frago_ui_component":"decision-card","pad":"${huge}"}` },
    };
    const userRec: MinimalRecordLike = {
      id: 'u1',
      seq: 3,
      ts: 3,
      kind: 'user.say',
      agent_path: [],
      payload: { text: huge },
    };
    expect(sanitizeRecordForCache(toolRec).payload._cache_truncated).toBe(true);
    expect(sanitizeRecordForCache(cardRec).payload._cache_truncated).toBeUndefined();
    expect(sanitizeRecordForCache(userRec).payload.text).toBe(huge);

    // 超 30 场优先级分片：35 场拆成 30 + 5，P0 排第一，不丢第 31~35 场
    const cands = Array.from({ length: 35 }, (_, i) => ({
      sessionId: `s-${i}`,
      isActiveSession: i === 34,
      running: i === 20,
      hasRunningWorker: false,
      needDecision: i === 15,
      queueCount: 0,
      inboxCount: 0,
      hasOptimistic: false,
      lastViewedAt: i * 100,
    }));
    const batches = buildReconcileBatches(cands, RECONCILE_MAX_BATCH_SESSIONS);
    expect(batches).toHaveLength(2);
    expect(batches[0]).toHaveLength(30);
    expect(batches[1]).toHaveLength(5);
    expect(batches[0][0]).toBe('s-34');
    expect(batches[0].slice(1, 3)).toContain('s-20');
    expect(batches[0].slice(1, 3)).toContain('s-15');
  });
});
