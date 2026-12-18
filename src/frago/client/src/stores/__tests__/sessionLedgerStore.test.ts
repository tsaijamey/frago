/**
 * Rev.3 Gate 3 · L3 统一结构化账本（useSessionLedgerStore）核心场景单测。
 *
 * 覆盖 PM-RELEASE-20261216-SESSION-LEDGER-3 全部核心验收红线：
 * 1. R3-C5 静态检索：L3 账本源码零 UI 提示文案字符串（无 rollbackNotice、无中文提示字面量）；
 * 2. 案例 A（慢 HTTP 晚到 vs 快 WS）：queue_rev 单调闸门拦截旧回包，绝不倒盖已清空的队列；
 * 3. 案例 A（WS 丢帧）：记录流落盘 user.say 触发 T4 因果核销，即时隐去幽灵排队项并标记待对账；
 * 4. 案例 B（浮窗 ↔ 会话选项卡同源）：浮窗入账 decision_answer 乐观意图后，useDecisionCards 同帧锁卡；失败即解锁；
 * 5. R3-C2 慢后端 30s 存活锁零误报 + 45s 软阈值转 stalled_checkable + 一键只读核对三态落点；
 * 6. server_boot_id 服务端重启重置、inbox_rev 物理分轨单调闸门与跨会话记录归属隔离。
 */

import { beforeEach, describe, expect, it } from 'vitest';
import { act, renderHook } from '@testing-library/react';
import storeSource from '../sessionLedgerStore.ts?raw';
import type { WorkbenchRecord } from '@/hooks/useWorkbenchRecords';
import { useDecisionCards } from '@/hooks/useDecisionCards';
import { humanizeModalSubmitError } from '@/components/employees/EmployeeInteractiveModal';
import {
  LEDGER_MAX_SESSIONS,
  STALLED_SOFT_THRESHOLD_MS,
  getIntentLifecycleState,
} from '@/ontology/runtime';
import {
  createEmptyLedgerEntry,
  getEffectiveLedgerQueueCount,
  localDayKey,
  selectEffectiveQueueItems,
  selectServerQueueItems,
  useSessionLedgerStore,
} from '@/stores/sessionLedgerStore';

function makeRecord(
  sid: string,
  seq: number,
  kind: WorkbenchRecord['kind'],
  payload: Record<string, unknown>,
  ts: number
): WorkbenchRecord {
  return {
    id: `${sid}-rec-${seq}`,
    session_id: sid,
    group_id: null,
    seq,
    ts,
    kind,
    agent_path: [],
    payload,
    raw_available: true,
  };
}

describe('Rev.3 Gate 3 · useSessionLedgerStore 纯结构化账本与同心圆护栏', () => {
  beforeEach(() => {
    useSessionLedgerStore.getState().reset();
  });

  it('R3-C5 静态检查：sessionLedgerStore.ts 彻底物理清零 rollbackNotice 及一切中文/英文 UI 提示字符串', () => {
    expect(storeSource).not.toMatch(/\brollbackNotice\b/);
    expect(storeSource).not.toMatch(/\bsetRollbackNotice\b/);
    expect(storeSource).not.toMatch(/\bsweepExpiredOptimistic\b/);
    expect(storeSource).not.toContain('刚才的提交尚未确认');
    // 剔除注释后，代码中严禁出现任何面向用户的中文字符串字面量
    const codeOnly = storeSource
      .replace(/\/\*[\s\S]*?\*\//g, '')
      .replace(/\/\/.*$/gm, '');
    expect(codeOnly).not.toMatch(/['"`][^'"`]*[\u4e00-\u9fff][^'"`]*['"`]/);
  });

  it('案例 A（慢 HTTP 晚到）：WS 推进至 queue_rev=2 清空队列后，晚到的 HTTP queue_rev=1 被严格拦截', () => {
    const sid = 'case-a-stale-http';
    const store = useSessionLedgerStore.getState();

    const wsRes = store.applyQueueSnapshot(sid, {
      items: [],
      queueRev: 2,
      serverBootId: 'boot-1',
    });
    expect(wsRes.accepted).toBe(true);
    expect(useSessionLedgerStore.getState().sessionsById[sid].watermark.queueRev).toBe(2);
    expect(selectEffectiveQueueItems(useSessionLedgerStore.getState().sessionsById[sid])).toEqual([]);

    const staleHttp = store.applyQueueSnapshot(sid, {
      items: [
        {
          id: 'ghost-1',
          text: '停止监控，汇报最新状态',
          skills: [],
          attachments: 0,
          created_at: 100_000,
        },
      ],
      queueRev: 1,
      serverBootId: 'boot-1',
    });
    expect(staleHttp.accepted).toBe(false);
    expect(useSessionLedgerStore.getState().sessionsById[sid].watermark.queueRev).toBe(2);
    expect(selectEffectiveQueueItems(useSessionLedgerStore.getState().sessionsById[sid])).toEqual([]);
  });

  it('案例 A（WS 丢帧）：记录流新出现匹配 user.say 时，T4 因果核销立即消除幽灵队列并请求对账', () => {
    const sid = 'case-a-ws-drop';
    const store = useSessionLedgerStore.getState();

    store.applyQueueSnapshot(sid, {
      items: [
        {
          id: 'q-ghost',
          text: '停止监控，立即汇报',
          skills: [],
          attachments: 0,
          created_at: 100_000,
        },
      ],
      queueRev: 1,
      serverBootId: 'boot-1',
    });

    const records: WorkbenchRecord[] = [
      makeRecord(sid, 1, 'user.say', { text: '停止监控，立即汇报' }, 100_970),
      makeRecord(sid, 2, 'agent.say', { text: '已停止监控，汇总如下。' }, 102_000),
    ];

    const outcome = store.applyRecordsSnapshot(sid, records, { serverBootId: 'boot-1' });
    expect(outcome.accepted).toBe(true);
    expect(outcome.needsQueueReconcile).toBe(true);

    const entry = useSessionLedgerStore.getState().sessionsById[sid];
    expect(entry.syncState).toBe('stale');
    expect(selectEffectiveQueueItems(entry, records)).toEqual([]);
  });

  it('案例 B（浮窗 ↔ 会话选项卡同源）：浮窗入账乐观决策意图当帧锁定 DecisionCard，失败即解锁', () => {
    const sid = 'case-b-modal-card';
    const cardRecord = makeRecord(
      sid,
      2,
      'tool.result',
      {
        status: 'ok',
        body: '{"frago_ui_component":"decision-card","question":"继续下一步？"}',
      },
      50_000
    );
    const records = [
      makeRecord(sid, 1, 'user.say', { text: '推进修复' }, 49_000),
      cardRecord,
    ];

    const { result } = renderHook(() =>
      useDecisionCards({
        sessionId: sid,
        records,
        blockedReason: null,
        onSendStart: () => undefined,
      })
    );

    expect(result.current.host.answerOf(cardRecord.id)).toBeNull();

    act(() => {
      useSessionLedgerStore.getState().addOptimisticIntent({
        clientIntentId: 'modal-int-1',
        sessionId: sid,
        kind: 'decision_answer',
        text: '【answer】A · 立即执行',
        lifecycleState: 'in_flight',
        baselineRecordMaxSeq: 2,
        source: 'modal',
        createdAt: 51_000,
      });
    });

    expect(result.current.host.answerOf(cardRecord.id)).toEqual({
      kind: 'pending',
      text: '【answer】A · 立即执行',
      at: 51_000,
    });

    act(() => {
      useSessionLedgerStore
        .getState()
        .transitionOptimisticIntent(sid, 'modal-int-1', 'failed', {
          errorCode: 'decision_submit_failed',
        });
    });
    expect(result.current.host.answerOf(cardRecord.id)).toBeNull();
  });

  it('R3-C2 慢后端 30s 存活锁零误报；45s 转 stalled_checkable 且不解锁卡片；确认缺失才转 failed 并保留原文', () => {
    const sid = 'sess-slow-backend';
    const store = useSessionLedgerStore.getState();

    store.applyQueueSnapshot(sid, {
      items: [{ id: 'q-1', text: '排队消息 1', skills: [], attachments: 0, created_at: 1_000 }],
      queueRev: 1,
    });

    store.addOptimisticIntent({
      clientIntentId: 'slow-1',
      sessionId: sid,
      kind: 'outbound',
      text: '执行长耗时任务',
      lifecycleState: 'in_flight',
      baselineRecordMaxSeq: 1,
      createdAt: 10_000,
    });

    // 30 秒仍持有存活锁：绝不误判失败、不转 stalled
    const at30s = store.sweepStalledIntents(new Set(['slow-1']), 40_000);
    expect(at30s.stalled).toHaveLength(0);
    expect(at30s.orphaned).toHaveLength(0);
    expect(
      getIntentLifecycleState(useSessionLedgerStore.getState().sessionsById[sid].optimistic[0])
    ).toBe('in_flight');

    // 45 秒软阈值：平稳转 stalled_checkable
    const at45s = store.sweepStalledIntents(new Set(['slow-1']), 10_000 + STALLED_SOFT_THRESHOLD_MS);
    expect(at45s.stalled).toHaveLength(1);
    expect(
      getIntentLifecycleState(useSessionLedgerStore.getState().sessionsById[sid].optimistic[0])
    ).toBe('stalled_checkable');

    // 只读对账证实未收到：转 failed 且保留结构化 errorCode 与原文
    store.applyReconcileCheckResult(sid, ['slow-1'], 'confirmed_missing', 60_000);
    const failedIntent = useSessionLedgerStore.getState().sessionsById[sid].optimistic[0];
    expect(getIntentLifecycleState(failedIntent)).toBe('failed');
    expect(failedIntent.errorCode).toBe('reconcile_unconfirmed');
    expect(failedIntent.text).toBe('执行长耗时任务');

    // 撤销墓碑在活跃态隐藏 q-1，失败后 q-1 恢复可见
    store.addOptimisticIntent({
      clientIntentId: 'del-1',
      sessionId: sid,
      kind: 'queue_delete',
      text: '',
      targetItemId: 'q-1',
      lifecycleState: 'in_flight',
      createdAt: 61_000,
    });
    expect(selectServerQueueItems(useSessionLedgerStore.getState().sessionsById[sid])).toEqual([]);
    store.transitionOptimisticIntent(sid, 'del-1', 'failed', { errorCode: 'queue_delete_failed' });
    expect(
      selectEffectiveQueueItems(useSessionLedgerStore.getState().sessionsById[sid]).map((i) => i.id)
    ).toEqual(['q-1']);
  });

  it('服务端重启（server_boot_id 变化）重置旧水标，并校验 inbox_rev 与 queue_rev 物理分轨单调闸门', () => {
    const sid = 'sess-boot-reset';
    const store = useSessionLedgerStore.getState();

    store.applyQueueSnapshot(sid, {
      items: [
        { id: 'q-ok', text: '正常人工排队', skills: [], attachments: 0, created_at: 1_000 },
        {
          id: 'q-poison',
          text: '<frago-async-callback>不应混入人工队列</frago-async-callback>',
          skills: [],
          attachments: 0,
          created_at: 1_100,
        },
      ],
      queueRev: 9,
      serverBootId: 'boot-old',
    });
    expect(
      useSessionLedgerStore.getState().sessionsById[sid].queue.items.map((it) => it.id)
    ).toEqual(['q-ok']);

    store.applyInboxSnapshot(sid, {
      count: 0,
      blocked_reason: null,
      items: [],
      inboxRev: 5,
      serverBootId: 'boot-old',
    });

    const staleInbox = store.applyInboxSnapshot(sid, {
      count: 2,
      blocked_reason: null,
      items: [],
      inboxRev: 3,
      serverBootId: 'boot-old',
    });
    expect(staleInbox.accepted).toBe(false);
    expect(useSessionLedgerStore.getState().sessionsById[sid].inbox.count).toBe(0);

    const changed = store.setServerBootId('boot-new');
    expect(changed).toBe(true);
    expect(useSessionLedgerStore.getState().sessionsById[sid].syncState).toBe('stale');

    const freshRes = store.applyQueueSnapshot(sid, {
      items: [{ id: 'q-after-boot', text: '重启后任务', skills: [], attachments: 0, created_at: 9_000 }],
      queueRev: 1,
      serverBootId: 'boot-new',
    });
    expect(freshRes.bootReset).toBe(true);
    expect(freshRes.accepted).toBe(true);
    expect(useSessionLedgerStore.getState().sessionsById[sid].watermark.queueRev).toBe(1);
    expect(useSessionLedgerStore.getState().sessionsById[sid].queue.items).toHaveLength(1);
  });

  it('F-03：浮窗提交失败异常文案严格映射为大白话，绝不露出 HTTP 500 或工程术语', () => {
    for (const raw of [
      new Error('HTTP 500'),
      new Error('HTTP 502'),
      new Error('Failed to fetch'),
      new Error('queue_rev mismatch'),
      new Error('server_boot_id invalid'),
      '',
    ]) {
      const msg = humanizeModalSubmitError(raw);
      expect(msg).not.toMatch(/HTTP\s*\d+|Failed to fetch|queue_rev|boot_id|ontology/i);
      expect(msg.length).toBeGreaterThan(4);
    }
    expect(humanizeModalSubmitError(new Error('该会话已归档，无法继续投递'))).toBe(
      '该会话已归档，无法继续投递'
    );
  });

  it('跨会话归属校验：applyRecordsSnapshot 与 appendPushedRecords 拦截父会话异源记录写入子会话投影', () => {
    const parentSid = 'e6930012-a8b6-4679-a236-0488ede1914f';
    const childSid = '1dfc716f-1a74-42cc-a77c-ea030ca8e533';
    const store = useSessionLedgerStore.getState();

    const childSeed = [
      makeRecord(childSid, 1, 'user.say', { text: '子会话原始任务' }, 10_000),
      makeRecord(childSid, 2, 'agent.say', { text: '子会话已完成交付' }, 11_000),
    ];
    store.applyRecordsSnapshot(childSid, childSeed, { reset: true });

    const parentLivePush = [
      makeRecord(parentSid, 99, 'agent.say', { text: '父会话活跃实时输出' }, 20_000),
    ];

    const rejectedSnap = store.applyRecordsSnapshot(childSid, parentLivePush, { reset: false });
    expect(rejectedSnap.accepted).toBe(false);

    const rejectedPush = store.appendPushedRecords(childSid, parentLivePush);
    expect(rejectedPush.accepted).toBe(false);
    expect(rejectedPush.rejectedForeignCount).toBe(1);

    const childItems = useSessionLedgerStore.getState().sessionsById[childSid].records.items;
    expect(childItems.map((r) => r.id)).toEqual([`${childSid}-rec-1`, `${childSid}-rec-2`]);
  });

  it('P0-1 热集准入过滤：冷历史列表绝不写入 sessionsById，仅收纳已有/激活/保活活跃/当天会话，且支持点击冷会话建账', () => {
    const store = useSessionLedgerStore.getState();
    const now = Date.now();
    const twoDaysAgo = now - 2 * 24 * 60 * 60 * 1000;

    // (a) 已在 sessionsById 中的条目（哪怕是历史冷会话，也允许就地更新）
    store.applyRuntimeSnapshot('s-existing', { running: false });
    // (b) 当前激活会话
    store.setActiveSession('s-active-cold');

    const coldBatch = Array.from({ length: 50 }, (_, i) => ({
      session_id: `s-cold-${i}`,
      status: 'done',
      need_decision: false,
      has_running_worker: false,
      queue_count: 0,
      callback_queued: false,
      callback_inbox: { count: 0, blocked_reason: null, items: [] },
      created_at: twoDaysAgo - i * 1000,
      last_active_at: twoDaysAgo - i * 1000,
    }));

    store.applySessionListSummaries([
      ...coldBatch,
      {
        session_id: 's-existing',
        status: 'done',
        need_decision: true,
        last_active_at: twoDaysAgo,
      },
      {
        session_id: 's-active-cold',
        status: 'done',
        last_active_at: twoDaysAgo,
      },
      {
        session_id: 's-running',
        status: 'running',
        last_active_at: twoDaysAgo,
      },
      {
        session_id: 's-lifecycle-running',
        status: 'idle',
        lifecycle_state: 'running',
        last_active_at: twoDaysAgo,
      },
      {
        session_id: 's-worker',
        status: 'idle',
        has_running_worker: true,
        last_active_at: twoDaysAgo,
      },
      {
        session_id: 's-need-decision',
        status: 'idle',
        need_decision: true,
        last_active_at: twoDaysAgo,
      },
      {
        session_id: 's-queue-nonempty',
        status: 'idle',
        queue_count: 2,
        last_active_at: twoDaysAgo,
      },
      {
        session_id: 's-cb-queued',
        status: 'idle',
        callback_queued: true,
        last_active_at: twoDaysAgo,
      },
      {
        session_id: 's-cb-inbox',
        status: 'idle',
        callback_inbox: { count: 1, blocked_reason: null, items: [], inbox_rev: 3 },
        last_active_at: twoDaysAgo,
      },
      {
        session_id: 's-today-active',
        status: 'done',
        created_at: twoDaysAgo,
        last_active_at: now,
      },
      {
        session_id: 's-today-created',
        status: 'idle',
        created_at: now,
        last_active_at: now,
      },
      {
        session_id: 's-no-ts-idle',
        status: 'idle',
      },
    ]);

    const byId = useSessionLedgerStore.getState().sessionsById;
    const keys = Object.keys(byId).sort();
    expect(keys).toEqual(
      [
        's-active-cold',
        's-cb-inbox',
        's-cb-queued',
        's-existing',
        's-lifecycle-running',
        's-need-decision',
        's-queue-nonempty',
        's-running',
        's-today-active',
        's-today-created',
        's-worker',
      ].sort()
    );
    expect(byId['s-cold-0']).toBeUndefined();
    expect(byId['s-cold-49']).toBeUndefined();
    expect(byId['s-no-ts-idle']).toBeUndefined();
    expect(byId['s-existing'].runtime.needDecision).toBe(true);
    expect(byId['s-cb-queued'].runtime.callbackQueued).toBe(true);
    expect(byId['s-cb-inbox'].inbox.count).toBe(1);
    expect(byId['s-cb-inbox'].watermark.inboxRev).toBe(3);
    expect(byId['s-today-active'].dayKey).toBe(localDayKey(now));
    // 历史保活会话保留其真实业务日期键，待其解除保活后可被跨日清仓正常回收
    expect(byId['s-need-decision'].dayKey).toBe(localDayKey(twoDaysAgo));

    // 用户点击任意冷历史会话切入详情页时，仍可正常建账并拉取记录、队列与回执
    store.setActiveSession('s-cold-0');
    const recRes = store.applyRecordsSnapshot(
      's-cold-0',
      [makeRecord('s-cold-0', 1, 'user.say', { text: '打开历史会话' }, twoDaysAgo)],
      { reset: true }
    );
    const qRes = store.applyQueueSnapshot('s-cold-0', { items: [], queueRev: 1 });
    const inbRes = store.applyInboxSnapshot('s-cold-0', {
      count: 0,
      blocked_reason: null,
      items: [],
      inboxRev: 1,
    });
    expect(recRes.accepted).toBe(true);
    expect(qRes.accepted).toBe(true);
    expect(inbRes.accepted).toBe(true);
    expect(useSessionLedgerStore.getState().sessionsById['s-cold-0'].records.items).toHaveLength(1);
    expect(useSessionLedgerStore.getState().sessionsById['s-cold-0'].viewedDayKey).toBe(
      localDayKey(now)
    );
  });

  it('P0-1 热集容量护栏：大量当天普通空闲会话受 LEDGER_MAX_SESSIONS 上限保护且不挤出保活活跃会话', () => {
    const store = useSessionLedgerStore.getState();
    const now = Date.now();
    const summaries = [
      ...Array.from({ length: LEDGER_MAX_SESSIONS + 40 }, (_, i) => ({
        session_id: `s-today-idle-${i}`,
        status: 'done',
        last_active_at: now - (LEDGER_MAX_SESSIONS + 40 - i) * 100,
      })),
      {
        session_id: 's-pinned-important',
        status: 'running',
        last_active_at: now - 3 * 24 * 60 * 60 * 1000,
      },
    ];
    store.applySessionListSummaries(summaries);
    const byId = useSessionLedgerStore.getState().sessionsById;
    expect(Object.keys(byId).length).toBeLessThanOrEqual(LEDGER_MAX_SESSIONS);
    expect(byId['s-pinned-important']).toBeDefined();
    // 优先保留最新活跃的当天会话
    expect(byId[`s-today-idle-${LEDGER_MAX_SESSIONS + 39}`]).toBeDefined();
  });

  it('MED-2 回归：跨日滞留的 200 条 evictable 冷会话在配额统计前先淘汰，绝不挤占当天新会话；queueCountHint 随列表回落可正常清仓', () => {
    const store = useSessionLedgerStore.getState();
    const now = Date.now();
    const yesterday = now - 24 * 60 * 60 * 1000;
    const yesterdayKey = localDayKey(yesterday);

    // 预填充 200 条昨天建账的普通会话（今天已变 evictable）
    const yesterdayEntries = Array.from({ length: LEDGER_MAX_SESSIONS }, (_, i) => {
      const entry = createEmptyLedgerEntry(`s-yest-${i}`, 'boot-1', yesterday);
      entry.dayKey = yesterdayKey;
      entry.viewedDayKey = null;
      return entry;
    });
    store.hydrateFromPersistence(yesterdayEntries, 'boot-1');
    expect(Object.keys(useSessionLedgerStore.getState().sessionsById)).toHaveLength(
      LEDGER_MAX_SESSIONS
    );

    // 今天产生 10 条新会话 + 1 条带 queue_count=3 的历史会话
    const todaySummaries = [
      ...Array.from({ length: 10 }, (_, i) => ({
        session_id: `s-today-new-${i}`,
        status: 'done',
        last_active_at: now - i * 1000,
      })),
      {
        session_id: 's-hist-queued',
        status: 'idle',
        queue_count: 3,
        last_active_at: yesterday,
      },
    ];
    store.applySessionListSummaries(todaySummaries);

    const byId = useSessionLedgerStore.getState().sessionsById;
    expect(byId['s-yest-0']).toBeUndefined();
    expect(byId[`s-yest-${LEDGER_MAX_SESSIONS - 1}`]).toBeUndefined();
    for (let i = 0; i < 10; i += 1) {
      expect(byId[`s-today-new-${i}`]).toBeDefined();
    }
    expect(byId['s-hist-queued']).toBeDefined();
    expect(byId['s-hist-queued'].runtime.queueCountHint).toBe(3);
    expect(getEffectiveLedgerQueueCount(byId['s-hist-queued'])).toBe(3);

    // 当服务端列表后续回报 queue_count=0（尚未加载 queue.loaded）时，解除 hint 保活并可被正常清仓
    store.applySessionListSummaries([
      {
        session_id: 's-hist-queued',
        status: 'idle',
        queue_count: 0,
        last_active_at: yesterday,
      },
    ]);
    expect(useSessionLedgerStore.getState().sessionsById['s-hist-queued']).toBeUndefined();
  });

  it('MED-3 回归：callbackSignalBySession 随热集淘汰同步回收，并在 bumpSessionCallbackSignal 时执行集合对齐裁剪', () => {
    const store = useSessionLedgerStore.getState();
    const now = Date.now();
    const yesterday = now - 24 * 60 * 60 * 1000;
    const yesterdayKey = localDayKey(yesterday);

    const coldEntries = Array.from({ length: 25 }, (_, i) => {
      const entry = createEmptyLedgerEntry(`s-old-sig-${i}`, 'boot-1', yesterday);
      entry.dayKey = yesterdayKey;
      entry.viewedDayKey = null;
      return entry;
    });
    const todayEntry = createEmptyLedgerEntry('s-today-keep', 'boot-1', now);
    store.hydrateFromPersistence([...coldEntries, todayEntry], 'boot-1');
    store.setActiveSession('s-active-keep');

    for (let i = 0; i < 25; i += 1) {
      store.bumpSessionCallbackSignal(`s-old-sig-${i}`);
    }
    store.bumpSessionCallbackSignal('s-today-keep');
    store.bumpSessionCallbackSignal('s-active-keep');
    expect(Object.keys(useSessionLedgerStore.getState().callbackSignalBySession)).toHaveLength(27);

    // 列表汇总触发跨日淘汰：所有已淘汰冷会话对应的 callbackSignal 键同步清空
    store.applySessionListSummaries([
      {
        session_id: 's-today-keep',
        status: 'done',
        last_active_at: now,
      },
    ]);
    const signalsAfterEvict = useSessionLedgerStore.getState().callbackSignalBySession;
    expect(Object.keys(signalsAfterEvict).sort()).toEqual(['s-active-keep', 's-today-keep']);

    // 兜底对齐裁剪：即使存在游离旧键，bumpSessionCallbackSignal 也按热集集合裁剪干净
    useSessionLedgerStore.setState((state) => ({
      callbackSignalBySession: {
        ...state.callbackSignalBySession,
        's-orphan-leaked-1': 9,
        's-orphan-leaked-2': 4,
      },
    }));
    store.bumpSessionCallbackSignal('s-today-keep');
    const signalsAfterBump = useSessionLedgerStore.getState().callbackSignalBySession;
    expect(signalsAfterBump['s-orphan-leaked-1']).toBeUndefined();
    expect(signalsAfterBump['s-orphan-leaked-2']).toBeUndefined();
    expect(signalsAfterBump['s-today-keep']).toBe(2);
    expect(signalsAfterBump['s-active-keep']).toBe(1);
  });
});
