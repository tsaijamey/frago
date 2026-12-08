import { describe, expect, it, vi, beforeEach, afterEach } from 'vitest';
import { act, renderHook, waitFor } from '@testing-library/react';
import { useEmployeeModalQueue } from '../useEmployeeModalQueue';
import type { WorkbenchSession } from '../useWorkbenchSessions';
import type { WorkbenchRecord } from '../useWorkbenchRecords';

function makeSession(overrides: Partial<WorkbenchSession> = {}): WorkbenchSession {
  return {
    session_id: 'ses-1',
    family: 'agy',
    title: '社交图文与卡片创作协查',
    directory: '/tmp/repo',
    created_at: 1_700_000_000_000,
    last_active_at: 1_700_000_050_000,
    last_reply_at: 1_700_000_050_000,
    agent_paths: [],
    status: 'done',
    lifecycle_state: 'awaiting_input',
    digest_done: null,
    digest_stuck: null,
    origin: 'human',
    parent_session_id: null,
    employee_id: 'social-media-writer',
    need_decision: true,
    ...overrides,
  };
}

function makeDecisionCardRecord(id = 'rec-1', question = '方向 A 新封面是否过关？'): WorkbenchRecord {
  const text = `请确认方案：

\`\`\`answer-needed-by-human
type: single-choice
question: "${question}"
why: "需确认后同步草稿箱"
options:
  - key: A
    label: "满意，继续"
    effect: "同步草稿箱"
    recommended: true
  - key: B
    label: "不满意，重做"
    effect: "重新出图"
\`\`\``;
  return {
    id,
    seq: 1,
    ts: 1_700_000_050_000,
    kind: 'agent.say',
    agent_path: [],
    session_id: 'ses-1',
    group_id: 'g-1',
    raw_available: false,
    payload: { text },
  } as unknown as WorkbenchRecord;
}

function makeUserReplyRecord(id = 'rec-2', text = '不满意，重做'): WorkbenchRecord {
  return {
    id,
    seq: 2,
    ts: 1_700_000_060_000,
    kind: 'user.say',
    agent_path: [],
    session_id: 'ses-1',
    group_id: 'g-2',
    raw_available: false,
    payload: { text },
  } as unknown as WorkbenchRecord;
}

const TITLES = new Map<string, string>([
  ['social-media-writer', '社交图文与卡片主笔'],
  ['stock', 'Stock 投研专员'],
]);

describe('useEmployeeModalQueue 外部已决策同步回收', () => {
  const originalFetch = globalThis.fetch;

  beforeEach(() => {
    vi.restoreAllMocks();
  });

  afterEach(() => {
    globalThis.fetch = originalFetch;
  });

  it('此前在浮窗未选（收起至胶囊），随后在会话内完成选择后，sessions 状态变更为非待拍板时立即从队列移除', async () => {
    globalThis.fetch = vi.fn().mockResolvedValue({
      ok: true,
      json: async () => ({ records: [makeDecisionCardRecord('rec-1')] }),
    } as Response);

    const s1 = makeSession();
    const { result, rerender } = renderHook(
      ({ sessions }) =>
        useEmployeeModalQueue({
          sessions,
          employeeTitles: TITLES,
          enabled: true,
        }),
      { initialProps: { sessions: [s1] } }
    );

    await waitFor(() => {
      expect(result.current.queue).toHaveLength(1);
      expect(result.current.activeItem?.sessionId).toBe('ses-1');
    });

    // 用户此前未在浮窗选，而是收起至胶囊（例如点了「去该会话查看」或 Esc）
    act(() => {
      result.current.closeModal(true);
    });
    expect(result.current.activeItem).toBeNull();
    expect(result.current.queue).toHaveLength(1);

    // 用户在会话里答复完决策卡，后端推送/轮询返回 need_decision=false, lifecycle_state='running'
    rerender({
      sessions: [
        makeSession({
          need_decision: false,
          lifecycle_state: 'running',
          status: 'running',
          last_active_at: 1_700_000_065_000,
        }),
      ],
    });

    await waitFor(() => {
      expect(result.current.queue).toHaveLength(0);
      expect(result.current.activeItem).toBeNull();
    });
  });

  it('浮窗正打开且未在浮窗内决策时，若外部已完成决策则自动移出并切至下一位（或收起）', async () => {
    globalThis.fetch = vi.fn().mockImplementation(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes('ses-1')) {
        return {
          ok: true,
          json: async () => ({ records: [makeDecisionCardRecord('rec-1', '问题一')] }),
        } as Response;
      }
      return {
        ok: true,
        json: async () => ({ records: [makeDecisionCardRecord('rec-2', '问题二')] }),
      } as Response;
    });

    const s1 = makeSession({ session_id: 'ses-1', employee_id: 'social-media-writer' });
    const s2 = makeSession({ session_id: 'ses-2', employee_id: 'stock' });

    const { result, rerender } = renderHook(
      ({ sessions }) =>
        useEmployeeModalQueue({
          sessions,
          employeeTitles: TITLES,
          enabled: true,
        }),
      { initialProps: { sessions: [s1, s2] } }
    );

    await waitFor(() => {
      expect(result.current.queue).toHaveLength(2);
      expect(result.current.activeItem?.sessionId).toBe('ses-1');
    });

    // ses-1 在外部完成决策，ses-2 仍在待拍板
    rerender({
      sessions: [
        makeSession({
          session_id: 'ses-1',
          employee_id: 'social-media-writer',
          need_decision: false,
          lifecycle_state: 'running',
          status: 'running',
        }),
        s2,
      ],
    });

    await waitFor(() => {
      expect(result.current.queue).toHaveLength(1);
      expect(result.current.activeItem?.sessionId).toBe('ses-2');
      expect(result.current.notice).toContain('已在会话中完成决策');
    });
  });

  it('即使会话仍处于 awaiting_input，只要 last_active_at 变化且尾部记录已有人类回复，重扫后立即回收旧条目', async () => {
    let answered = false;
    globalThis.fetch = vi.fn().mockImplementation(async () => ({
      ok: true,
      json: async () => ({
        records: answered
          ? [makeDecisionCardRecord('rec-1'), makeUserReplyRecord('rec-2')]
          : [makeDecisionCardRecord('rec-1')],
      }),
    }) as Response);

    const { result, rerender } = renderHook(
      ({ sessions }) =>
        useEmployeeModalQueue({
          sessions,
          employeeTitles: TITLES,
          enabled: true,
        }),
      { initialProps: { sessions: [makeSession()] } }
    );

    await waitFor(() => {
      expect(result.current.queue).toHaveLength(1);
    });

    // 用户回复落盘，last_active_at 递增，但 lifecycle_state 尚未切换出 awaiting_input
    answered = true;
    rerender({
      sessions: [
        makeSession({
          last_active_at: 1_700_000_060_000,
          lifecycle_state: 'awaiting_input',
          need_decision: false,
        }),
      ],
    });

    await waitFor(() => {
      expect(result.current.queue).toHaveLength(0);
      expect(result.current.activeItem).toBeNull();
    });
  });

  it('在浮窗内完成决策后（decided=true），即使后端 sessions 随后更新为非待拍板也绝不自动关窗', async () => {
    globalThis.fetch = vi.fn().mockResolvedValue({
      ok: true,
      json: async () => ({ records: [makeDecisionCardRecord('rec-1')] }),
    } as Response);

    const { result, rerender } = renderHook(
      ({ sessions }) =>
        useEmployeeModalQueue({
          sessions,
          employeeTitles: TITLES,
          enabled: true,
        }),
      { initialProps: { sessions: [makeSession()] } }
    );

    await waitFor(() => {
      expect(result.current.activeItem?.sessionId).toBe('ses-1');
    });

    act(() => {
      result.current.markDecided('已选择 [A] 满意，继续');
    });
    expect(result.current.decided).toBe(true);
    expect(result.current.queue).toHaveLength(0);
    expect(result.current.activeItem?.sessionId).toBe('ses-1');

    // 后端随后推送会话进入 running
    rerender({
      sessions: [
        makeSession({
          need_decision: false,
          lifecycle_state: 'running',
          status: 'running',
        }),
      ],
    });

    // 仍保留已决策复核态浮窗，不自动关闭
    expect(result.current.activeItem?.sessionId).toBe('ses-1');
    expect(result.current.decided).toBe(true);
  });

  it('clearBySessionId 立即清理队列并防旧卡竞态回弹，但允许同会话后续新决策卡正常入队', async () => {
    let cardId = 'rec-1';
    globalThis.fetch = vi.fn().mockImplementation(async () => ({
      ok: true,
      json: async () => ({ records: [makeDecisionCardRecord(cardId)] }),
    }) as Response);

    const { result, rerender } = renderHook(
      ({ sessions }) =>
        useEmployeeModalQueue({
          sessions,
          employeeTitles: TITLES,
          enabled: true,
        }),
      { initialProps: { sessions: [makeSession()] } }
    );

    await waitFor(() => {
      expect(result.current.queue).toHaveLength(1);
    });

    act(() => {
      result.current.clearBySessionId('ses-1');
    });
    expect(result.current.queue).toHaveLength(0);
    expect(result.current.activeItem).toBeNull();

    // 竞态：后端短时间内仍返回旧时间戳与 need_decision=true，同一张 rec-1 不应回弹
    rerender({
      sessions: [makeSession({ last_active_at: 1_700_000_051_000 })],
    });
    await waitFor(() => {
      expect(result.current.queue).toHaveLength(0);
    });

    // 后续同一会话发出全新的决策卡 rec-99 -> 正常入队
    cardId = 'rec-99';
    rerender({
      sessions: [
        makeSession({
          last_reply_at: 1_700_000_090_000,
          last_active_at: 1_700_000_090_000,
        }),
      ],
    });
    await waitFor(() => {
      expect(result.current.queue).toHaveLength(1);
      expect(result.current.queue[0].recordId).toBe('rec-99');
    });
  });
});
