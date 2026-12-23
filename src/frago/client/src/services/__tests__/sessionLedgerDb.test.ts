/**
 * Rev.3 Gate 4C (Phase 3) · 受控浏览器持久化账本（frago_session_ledger_v1）单测。
 *
 * 覆盖：
 * 1. scope_key 隔离与异会话记录过滤；
 * 2. 跨午夜四道 GC 防线 + pinned_active 保活豁免（need_decision / hasDraft / running / active）；
 * 3. 32KB 工具原始输出裁剪与人机正文/拍板卡严禁裁剪红线；
 * 4. IndexedDB 不可用或抛错时静默降级 degraded_memory_only，零异常阻断。
 */

import { beforeEach, describe, expect, it } from 'vitest';
import { LEDGER_TOOL_RESULT_MAX_BYTES } from '@/ontology/runtime';
import {
  SessionLedgerPersistence,
  buildControlledPersistenceSnapshot,
} from '@/services/sessionLedgerDb';
import { createEmptyLedgerEntry, useSessionLedgerStore } from '@/stores/sessionLedgerStore';
import type { WorkbenchRecord } from '@/hooks/useWorkbenchRecords';

function rec(
  sid: string,
  seq: number,
  kind: WorkbenchRecord['kind'],
  payload: Record<string, unknown>
): WorkbenchRecord {
  return {
    id: `${sid}-r-${seq}`,
    session_id: sid,
    group_id: null,
    seq,
    ts: 1000 + seq,
    kind,
    agent_path: [],
    payload,
    raw_available: true,
  };
}

describe('Rev.3 Gate 4C · 受控浏览器持久化账本（frago_session_ledger_v1）', () => {
  beforeEach(() => {
    useSessionLedgerStore.getState().reset();
  });

  it('跨午夜 GC 自动清理过期普通会话，同时严格保活 needDecision / hasDraft / running 会话，并遵守 32KB 裁剪禁区', () => {
    const huge = 'Z'.repeat(LEDGER_TOOL_RESULT_MAX_BYTES + 4096);

    const oldNormal = {
      ...createEmptyLedgerEntry('s-old-normal', 'boot-1', 1000),
      dayKey: '2026-12-16',
    };
    const oldNeedDecision = {
      ...createEmptyLedgerEntry('s-old-decision', 'boot-1', 1000),
      dayKey: '2026-12-16',
      runtime: { sessionId: 's-old-decision', needDecision: true },
      records: {
        items: [
          rec('s-old-decision', 1, 'tool.result', { body: huge }),
          rec('s-old-decision', 2, 'tool.result', {
            body: `{"frago_ui_component":"decision-card","pad":"${huge}"}`,
          }),
          rec('s-old-decision', 3, 'user.say', { text: huge }),
          // 刻意混入异会话记录，确认持久化快照前也被严格过滤
          rec('foreign-session', 4, 'agent.say', { text: '不应入库' }),
        ],
        hasOlder: false,
        loaded: true,
      },
    };
    const oldWithDraft = {
      ...createEmptyLedgerEntry('s-old-draft', 'boot-1', 1000),
      dayKey: '2026-12-16',
      hasDraft: true,
    };

    const snap = buildControlledPersistenceSnapshot(
      [oldNormal, oldNeedDecision, oldWithDraft],
      {
        scopeKey: 'origin:http://127.0.0.1:8093',
        activeSessionId: null,
        todayKey: '2026-12-17',
      }
    );

    expect(snap.deleteSessionIds).toEqual(['s-old-normal']);
    expect(snap.heads.map((h) => h.session_id).sort()).toEqual(['s-old-decision', 's-old-draft']);
    expect(snap.heads.every((h) => h.scope_key === 'origin:http://127.0.0.1:8093')).toBe(true);

    const tail = snap.tails.find((t) => t.session_id === 's-old-decision');
    expect(tail).toBeDefined();
    expect(tail!.items.map((r) => r.session_id)).toEqual([
      's-old-decision',
      's-old-decision',
      's-old-decision',
    ]);
    // 普通 tool.result 被裁剪，拍板卡与 user.say 严禁裁剪
    expect(tail!.items[0].payload._cache_truncated).toBe(true);
    expect(tail!.items[1].payload._cache_truncated).toBeUndefined();
    expect(tail!.items[2].payload.text).toBe(huge);
  });

  it('IndexedDB 不可用或被隐私模式拒绝时，静默降级为 degraded_memory_only 且绝不抛错', async () => {
    const noIdb = new SessionLedgerPersistence({
      scopeKey: 'origin:test',
      idbFactory: null,
    });
    const res1 = await noIdb.hydrate();
    expect(res1).toEqual({ hydratedCount: 0, degraded: true });
    expect(useSessionLedgerStore.getState().persistenceMode).toBe('degraded_memory_only');
    expect(await noIdb.flushNow()).toBe(false);

    // 模拟 indexedDB.open 抛出 SecurityError
    useSessionLedgerStore.getState().reset();
    const throwingIdb = {
      open: () => {
        throw new Error('SecurityError: The operation is insecure.');
      },
    } as unknown as IDBFactory;
    const p2 = new SessionLedgerPersistence({
      scopeKey: 'origin:test',
      idbFactory: throwingIdb,
    });
    const res2 = await p2.hydrate();
    expect(res2).toEqual({ hydratedCount: 0, degraded: true });
    expect(useSessionLedgerStore.getState().persistenceMode).toBe('degraded_memory_only');
  });

  it('多页签防互删与显式 tombstone 回归：仅删除显式 markSessionMissing 墓碑，绝不误删他页签今日会话，且强制执行 40 尾部硬闸', () => {
    const today = '2026-12-17';
    // 构造 45 个会话：前 25 个在内存中已被 trimMemoryRecordWindows 清空 records.items，但 DB 中仍留有存量 tails
    const entries = Array.from({ length: 45 }, (_, i) => ({
      ...createEmptyLedgerEntry(`s-${i}`, 'boot-1', 1000 + i * 100),
      dayKey: today,
      lastViewedAt: 1000 + i * 100,
    }));
    const existingTailBytes = new Map<string, number>();
    for (let i = 0; i < 45; i += 1) {
      existingTailBytes.set(`s-${i}`, 2048);
    }
    const otherTabTodayHead = {
      scoped_key: 'origin:http://127.0.0.1:8093::s-other-tab-today',
      scope_key: 'origin:http://127.0.0.1:8093',
      session_id: 's-other-tab-today',
      dayKey: today,
      viewedDayKey: today,
      lastViewedAt: 999_999,
      watermark: createEmptyLedgerEntry('s-other-tab-today', 'boot-1', 999_999).watermark,
      runtime: { sessionId: 's-other-tab-today' },
      queue: createEmptyLedgerEntry('s-other-tab-today', 'boot-1', 999_999).queue,
      inbox: createEmptyLedgerEntry('s-other-tab-today', 'boot-1', 999_999).inbox,
      optimistic: [],
      lastObservedUserSeq: 0,
      hasDraft: false,
    };
    const otherTabOldHead = {
      ...otherTabTodayHead,
      scoped_key: 'origin:http://127.0.0.1:8093::s-other-tab-expired',
      session_id: 's-other-tab-expired',
      dayKey: '2026-12-15',
      viewedDayKey: null,
      lastViewedAt: 100,
    };

    const snap = buildControlledPersistenceSnapshot(entries, {
      scopeKey: 'origin:http://127.0.0.1:8093',
      activeSessionId: 's-44',
      todayKey: today,
      existingPersistedTailBytesBySession: existingTailBytes,
      tombstonedSessionIds: new Set(['s-deleted-on-server']),
      existingPersistedHeads: [otherTabTodayHead, otherTabOldHead],
    });

    // 显式 tombstone 与跨日过期旧会话进入删除清单，但另一页签今天打开的会话绝不被误删！
    expect(snap.deleteSessionIds).toContain('s-deleted-on-server');
    expect(snap.deleteSessionIds).toContain('s-other-tab-expired');
    expect(snap.deleteSessionIds).not.toContain('s-other-tab-today');
    // 超过 40 个存量尾部时，最早查看的 5 个（s-0..s-4）必须被逐出尾部
    expect(snap.evictTailSessionIds).toEqual(['s-0', 's-1', 's-2', 's-3', 's-4']);
  });

  it('MED-2 回归：queue.loaded === false 时采用 queueCountHint 兜底保活，queue.loaded === true 时以权威空队列为准', () => {
    const oldHintEntry = {
      ...createEmptyLedgerEntry('s-old-queue-hint', 'boot-1', 1000),
      dayKey: '2026-12-16',
      runtime: { sessionId: 's-old-queue-hint', queueCountHint: 2 },
    };
    const oldLoadedEmptyEntry = {
      ...createEmptyLedgerEntry('s-old-queue-loaded-empty', 'boot-1', 1000),
      dayKey: '2026-12-16',
      runtime: { sessionId: 's-old-queue-loaded-empty', queueCountHint: 2 },
      queue: {
        items: [],
        queueSuspended: false,
        blockReason: null,
        effectiveBlockedByCard: false,
        headIsCardAnswer: false,
        loaded: true,
      },
    };

    const snap = buildControlledPersistenceSnapshot([oldHintEntry, oldLoadedEmptyEntry], {
      scopeKey: 'origin:http://127.0.0.1:8093',
      activeSessionId: null,
      todayKey: '2026-12-17',
    });

    expect(snap.heads.map((h) => h.session_id)).toEqual(['s-old-queue-hint']);
    expect(snap.deleteSessionIds).toEqual(['s-old-queue-loaded-empty']);
  });
});
