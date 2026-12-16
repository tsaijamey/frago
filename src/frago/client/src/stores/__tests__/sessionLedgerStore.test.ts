/**
 * Phase 2 Gate 2-4 · L1 统一会话状态层（useSessionLedgerStore）核心场景单测。
 *
 * 覆盖放行单 PM-RELEASE-20261216-SESSION-LEDGER-2 全部核心验收红线：
 * 1. 案例 A（慢 HTTP 晚到 vs 快 WS）：queue_rev 单调闸门拦截旧回包，绝不倒盖已清空的队列；
 * 2. 案例 A（WS 丢帧）：记录流落盘 user.say 触发 T4 因果核销，即时隐去幽灵排队项并标记待对账；
 * 3. 案例 B（浮窗 ↔ 会话选项卡同源）：浮窗入账 decision_answer 乐观意图后，useDecisionCards 同帧锁卡；失败即撤；
 * 4. 5s 乐观超时巡检：克制人话回滚提示（零工程术语）且标记 stale；
 * 5. server_boot_id 服务端重启重置与 inbox_rev 单调闸门。
 */

import { beforeEach, describe, expect, it } from 'vitest';
import { act, renderHook } from '@testing-library/react';
import type { WorkbenchRecord } from '@/hooks/useWorkbenchRecords';
import { useDecisionCards } from '@/hooks/useDecisionCards';
import { humanizeModalSubmitError } from '@/components/employees/EmployeeInteractiveModal';
import {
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
    id: `rec-${seq}`,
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

describe('Phase 2 · useSessionLedgerStore 统一账本与单调闸门', () => {
  beforeEach(() => {
    useSessionLedgerStore.getState().reset();
  });

  it('案例 A（慢 HTTP 晚到）：WS 推进至 queue_rev=2 清空队列后，晚到的 HTTP queue_rev=1 被严格拦截', () => {
    const sid = 'case-a-stale-http';
    const store = useSessionLedgerStore.getState();

    // 快 WS 先到：消息已出队投递，queue_rev=2, items=[]
    const wsRes = store.applyQueueSnapshot(sid, {
      items: [],
      queueRev: 2,
      serverBootId: 'boot-1',
    });
    expect(wsRes.accepted).toBe(true);
    expect(useSessionLedgerStore.getState().sessionsById[sid].watermark.queueRev).toBe(2);
    expect(selectEffectiveQueueItems(useSessionLedgerStore.getState().sessionsById[sid])).toEqual([]);

    // 慢 POST /queue HTTP 回包晚到：携带旧 queue_rev=1 与已出队的幽灵消息 #1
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

    // WS 丢了出队广播，但记录流里已经落盘了 0.97s 后发出的 user.say
    const records: WorkbenchRecord[] = [
      makeRecord(sid, 1, 'user.say', { text: '停止监控，立即汇报' }, 100_970),
      makeRecord(sid, 2, 'agent.say', { text: '已停止监控，汇总如下。' }, 102_000),
    ];

    const outcome = store.applyRecordsSnapshot(sid, records, { serverBootId: 'boot-1' });
    expect(outcome.accepted).toBe(true);
    expect(outcome.needsQueueReconcile).toBe(true);

    const entry = useSessionLedgerStore.getState().sessionsById[sid];
    expect(entry.syncState).toBe('stale');
    // 纯派生队列视图即时隐藏幽灵项，用户不再看到"已发出但还排 #1"的假象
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

    // 浮窗点击“确认拍板”当帧写入统一账本
    act(() => {
      useSessionLedgerStore.getState().addOptimisticIntent({
        clientIntentId: 'modal-int-1',
        sessionId: sid,
        kind: 'decision_answer',
        text: '【answer】A · 立即执行',
        source: 'modal',
        createdAt: 51_000,
      });
    });

    expect(result.current.host.answerOf(cardRecord.id)).toEqual({
      kind: 'pending',
      text: '【answer】A · 立即执行',
      at: 51_000,
    });

    // 若浮窗发送失败回滚，卡片立即恢复可点
    act(() => {
      useSessionLedgerStore.getState().ackOptimisticIntent(sid, 'modal-int-1');
    });
    expect(result.current.host.answerOf(cardRecord.id)).toBeNull();
  });

  it('乐观撤销墓碑（queue_delete）隔离生效，且 5s 超时巡检产生克制人话提示（无工程术语）', () => {
    const sid = 'sess-opt-timeout';
    const store = useSessionLedgerStore.getState();

    store.applyQueueSnapshot(sid, {
      items: [
        { id: 'q-1', text: '排队消息 1', skills: [], attachments: 0, created_at: 1_000 },
      ],
      queueRev: 1,
    });

    store.addOptimisticIntent({
      clientIntentId: 'del-1',
      sessionId: sid,
      kind: 'queue_delete',
      text: '',
      targetItemId: 'q-1',
      createdAt: 2_000,
    });

    // 墓碑立刻隐藏 q-1，但不篡改底层权威 items
    const midEntry = useSessionLedgerStore.getState().sessionsById[sid];
    expect(midEntry.queue.items).toHaveLength(1);
    expect(selectServerQueueItems(midEntry)).toEqual([]);
    expect(selectEffectiveQueueItems(midEntry)).toEqual([]);

    // 超过 5000ms 未获服务端确认：自动超时回滚并给出克制人话提示
    const expired = store.sweepExpiredOptimistic(7_100);
    expect(expired).toHaveLength(1);
    const afterEntry = useSessionLedgerStore.getState().sessionsById[sid];
    expect(afterEntry.syncState).toBe('stale');
    expect(afterEntry.rollbackNotice).toBeTruthy();
    expect(afterEntry.rollbackNotice).not.toMatch(/queue_rev|HTTP|ontology|boot_id/i);
    // 撤销墓碑回滚后，真实队列项重新可见
    expect(selectEffectiveQueueItems(afterEntry).map((i) => i.id)).toEqual(['q-1']);
  });

  it('服务端重启（server_boot_id 变化）重置旧水标，并校验 inbox_rev 单调闸门', () => {
    const sid = 'sess-boot-reset';
    const store = useSessionLedgerStore.getState();

    store.applyQueueSnapshot(sid, { items: [], queueRev: 9, serverBootId: 'boot-old' });
    store.applyInboxSnapshot(sid, {
      count: 0,
      blocked_reason: null,
      items: [],
      inboxRev: 5,
      serverBootId: 'boot-old',
    });

    // 同 boot_id 下旧 inbox_rev=3 必须被丢弃
    const staleInbox = store.applyInboxSnapshot(sid, {
      count: 2,
      blocked_reason: null,
      items: [],
      inboxRev: 3,
      serverBootId: 'boot-old',
    });
    expect(staleInbox.accepted).toBe(false);
    expect(useSessionLedgerStore.getState().sessionsById[sid].inbox.count).toBe(0);

    // 服务端重启更换 boot_id：标记 stale，且允许更小的 queueRev=1 重置采纳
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

  it('F-04：5s 乐观排队超时保留草稿回填与提示并可清除；全局会话列表批量写入运行态与回执摘要', () => {
    const sid = 'sess-f04-rollback';
    const store = useSessionLedgerStore.getState();

    store.addOptimisticIntent({
      clientIntentId: 'opt-q-add-1',
      sessionId: sid,
      kind: 'queue_add',
      text: '千万别丢这条排队草稿',
      source: 'composer',
      createdAt: 10_000,
    });

    const expired = store.sweepExpiredOptimistic(15_500);
    expect(expired).toHaveLength(1);
    const entry = useSessionLedgerStore.getState().sessionsById[sid];
    expect(entry.rollbackNotice).toBe('刚才的提交尚未确认，已保留内容可重试');
    expect(entry.rollbackDraft).toEqual({ text: '千万别丢这条排队草稿', at: 15_500 });

    // R2-02：被动只读 GET /queue 或 reconcile 快照不得过早抹除超时回滚提示
    store.applyQueueSnapshot(sid, { items: [], queueRev: 1 });
    expect(useSessionLedgerStore.getState().sessionsById[sid].rollbackNotice).toBe(
      '刚才的提交尚未确认，已保留内容可重试'
    );

    // 仅在用户主动关闭（clearRollbackNotice）或发起新提交时清空
    store.clearRollbackNotice(sid);
    expect(useSessionLedgerStore.getState().sessionsById[sid].rollbackNotice).toBeNull();
    expect(useSessionLedgerStore.getState().sessionsById[sid].rollbackDraft).toBeNull();

    // R2-01：evictRecordsWindow 同步清理记录窗口
    store.applyRecordsSnapshot(sid, [makeRecord(sid, 1, 'user.say', { text: 'hi' }, 1000)]);
    expect(useSessionLedgerStore.getState().sessionsById[sid].records.loaded).toBe(true);
    store.evictRecordsWindow(sid);
    expect(useSessionLedgerStore.getState().sessionsById[sid].records.loaded).toBe(false);
    expect(useSessionLedgerStore.getState().sessionsById[sid].records.items).toEqual([]);

    // 全局会话列表切流写入 L1 状态层
    store.applySessionListSummaries([
      {
        session_id: 's-list-1',
        status: 'running',
        need_decision: true,
        has_running_worker: true,
        callback_inbox: { count: 1, blocked_reason: null, items: [], inbox_rev: 2 },
      },
    ]);
    const listEntry = useSessionLedgerStore.getState().sessionsById['s-list-1'];
    expect(listEntry.runtime.running).toBe(true);
    expect(listEntry.runtime.needDecision).toBe(true);
    expect(listEntry.runtime.hasRunningWorker).toBe(true);
    expect(listEntry.inbox.count).toBe(1);
    expect(listEntry.watermark.inboxRev).toBe(2);
  });
});
