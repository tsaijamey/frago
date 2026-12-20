/**
 * 排队投进去的那一单，信封怎么走（Gate 4A 统一 L3 账本单源版）。
 *
 * 服务端当场回「accepted_queued」时信封持续显示「排队中」，直到那句话真的落进记录流（record.seq > baselineRecordMaxSeq）才静默退场。
 */
import { act, renderHook, waitFor } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import {
  clearWorkbenchRecordsCache,
  PAGE_SIZE,
  useWorkbenchRecords,
  type WorkbenchRecord,
} from '../useWorkbenchRecords';
import { useSessionLedgerStore } from '@/stores/sessionLedgerStore';

const SID = 'core_18dbe0cfd02cb8a00000865f0000';

function record(
  seq: number,
  kind: WorkbenchRecord['kind'],
  payload: Record<string, unknown>
): WorkbenchRecord {
  return {
    id: `rec-${seq}`,
    session_id: SID,
    group_id: null,
    seq,
    ts: Date.now(),
    kind,
    agent_path: [],
    payload,
    raw_available: true,
  };
}

function stubSession(total: number) {
  return vi.fn(async () => {
    const start = Math.max(0, total - PAGE_SIZE);
    const seqs = Array.from({ length: total - start }, (_, i) => start + i);
    return {
      ok: true,
      json: async () => seqs.map((s) => record(s, 'agent.say', { text: `第 ${s} 条` })),
    } as Response;
  });
}

async function opened() {
  vi.stubGlobal('fetch', stubSession(0));
  const { result } = renderHook(() => useWorkbenchRecords(SID));
  await waitFor(() => expect(result.current.loading).toBe(false));
  return result;
}

describe('排队投进去的那一单（L3 账本单源派生）', () => {
  beforeEach(() => {
    clearWorkbenchRecordsCache();
    vi.unstubAllGlobals();
  });

  it('accepted_queued 态信封持续挂在「排队中」，直到新 user.say 落盘（seq > baseline）才退场', async () => {
    const result = await opened();

    act(() => {
      const store = useSessionLedgerStore.getState();
      store.addOptimisticIntent({
        clientIntentId: 'ci-queued-1',
        sessionId: SID,
        kind: 'outbound',
        text: '接着干',
        lifecycleState: 'accepted_queued',
        baselineRecordMaxSeq: 0,
        createdAt: Date.now(),
      });
    });

    expect(result.current.outbound).toHaveLength(1);
    expect(result.current.outbound[0].state).toBe('queued');

    act(() => {
      useSessionLedgerStore.getState().appendPushedRecords(SID, [
        record(1, 'user.say', { text: '接着干' }),
      ]);
    });

    expect(result.current.outbound).toHaveLength(0);
  });

  it('直发态意图转为 settled 后信封立即退场', async () => {
    const result = await opened();

    act(() => {
      const store = useSessionLedgerStore.getState();
      store.addOptimisticIntent({
        clientIntentId: 'ci-direct-1',
        sessionId: SID,
        kind: 'outbound',
        text: '接着干',
        lifecycleState: 'in_flight',
        baselineRecordMaxSeq: 0,
        createdAt: Date.now(),
      });
    });
    expect(result.current.outbound).toHaveLength(1);
    expect(result.current.outbound[0].state).toBe('sent');

    act(() => {
      useSessionLedgerStore.getState().transitionOptimisticIntent(SID, 'ci-direct-1', 'settled');
    });

    expect(result.current.outbound).toHaveLength(0);
  });
});
