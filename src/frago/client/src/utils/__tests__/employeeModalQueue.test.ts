import { describe, expect, it } from 'vitest';
import * as yaml from 'js-yaml';
import type { WorkbenchRecord } from '@/hooks/useWorkbenchRecords';
import type { WorkbenchSession } from '@/hooks/useWorkbenchSessions';
import {
  EMQ_MAX_TIMEOUT_REQUEUE,
  EMQ_RING_C,
  computeCountdownRing,
  enqueueModalItem,
  extractLastMermaidBlock,
  extractModalTriggerFromRecords,
  hasExhaustedTimeoutRound,
  isSessionWaitingDecision,
  promoteEmployeeToHead,
  removeModalItem,
  requeueItemToTail,
  resolveSessionEmployeeOwner,
  type EmployeeModalQueueItem,
} from '../employeeModalQueue';

function makeSession(overrides: Partial<WorkbenchSession> = {}): WorkbenchSession {
  return {
    session_id: 'ses-1',
    family: 'claude-code',
    title: '测试会话',
    directory: '/tmp/repo',
    created_at: 1_700_000_000_000,
    last_active_at: 1_700_000_050_000,
    last_reply_at: 1_700_000_050_000,
    agent_paths: [],
    status: 'idle',
    digest_done: null,
    digest_stuck: null,
    origin: 'human',
    parent_session_id: null,
    employee_id: 'stock',
    need_decision: true,
    ...overrides,
  };
}

function makeRecord(overrides: Partial<WorkbenchRecord> = {}): WorkbenchRecord {
  return {
    id: 'rec-1',
    seq: 1,
    ts: 1_700_000_050_000,
    kind: 'agent.say',
    agent_path: [],
    payload: { text: '' },
    ...overrides,
  } as WorkbenchRecord;
}

const STOP_CARD_TEXT = `请确认方案：

\`\`\`answer-needed-by-human
type: single-choice
question: "是否按方案 A 推进？"
why: "方案 A 风险最低"
options:
  - key: A
    label: "执行方案 A"
    effect: "立即开始执行"
    recommended: true
  - key: B
    label: "暂缓执行"
    effect: "保留现状等待复核"
\`\`\``;

describe('employeeModalQueue 本体归属与触发判定', () => {
  it('沿 parent_session_id 血缘链把关联 Worker 会话归属到所属员工并标注 sourceType=worker', () => {
    const empSession = makeSession({ session_id: 'emp-s1', employee_id: 'frago-pm', origin: 'human' });
    const workerSession = makeSession({
      session_id: 'wrk-s1',
      employee_id: null,
      origin: 'worker',
      parent_session_id: 'emp-s1',
      title: 'Worker 调研任务',
    });
    const byId = new Map<string, WorkbenchSession>([
      [empSession.session_id, empSession],
      [workerSession.session_id, workerSession],
    ]);

    expect(resolveSessionEmployeeOwner(empSession, byId)).toEqual({
      employeeId: 'frago-pm',
      sourceType: 'employee',
      workerTaskTitle: undefined,
    });
    expect(resolveSessionEmployeeOwner(workerSession, byId)).toEqual({
      employeeId: 'frago-pm',
      sourceType: 'worker',
      workerTaskTitle: 'Worker 调研任务',
    });
  });

  it('仅当存在最后一个与 stop 相关的未决交互卡时才触发 stop_card', () => {
    const session = makeSession();
    const owner = { employeeId: 'stock', sourceType: 'employee' as const };

    // 正常停驻在最后一张交互卡
    const valid = extractModalTriggerFromRecords({
      session,
      owner,
      yaml,
      records: [
        makeRecord({ id: 'u1', seq: 1, kind: 'user.say', payload: { text: '帮我分析' } }),
        makeRecord({ id: 'a1', seq: 2, kind: 'agent.say', payload: { text: STOP_CARD_TEXT } }),
      ],
    });
    expect(valid).not.toBeNull();
    expect(valid?.triggerKind).toBe('stop_card');
    expect(valid?.isLastStopCard).toBe(true);
    expect(valid?.title).toBe('是否按方案 A 推进？');

    // 卡片后已有新的 agent.say（非最后一个 stop 相关卡片）→ 严禁触发
    const superseded = extractModalTriggerFromRecords({
      session,
      owner,
      yaml,
      records: [
        makeRecord({ id: 'a1', seq: 1, kind: 'agent.say', payload: { text: STOP_CARD_TEXT } }),
        makeRecord({ id: 'a2', seq: 2, kind: 'agent.say', payload: { text: '我已经继续往下执行完了。' } }),
      ],
    });
    expect(superseded).toBeNull();

    // 卡片后已有人类回复（历史旧卡）→ 严禁触发
    const answered = extractModalTriggerFromRecords({
      session,
      owner,
      yaml,
      records: [
        makeRecord({ id: 'a1', seq: 1, kind: 'agent.say', payload: { text: STOP_CARD_TEXT } }),
        makeRecord({ id: 'u2', seq: 2, kind: 'user.say', payload: { text: '【answer】A' } }),
      ],
    });
    expect(answered).toBeNull();
  });

  it('会话仍在运行中或有活跃子任务/跨岗协作时不进待拍板，且 awaiting_input+need_decision=false 绝不误判为待拍板', () => {
    expect(
      isSessionWaitingDecision(
        makeSession({ status: 'running', lifecycle_state: 'running', need_decision: true })
      )
    ).toBe(false);
    expect(
      isSessionWaitingDecision(
        makeSession({ status: 'idle', lifecycle_state: 'queued', need_decision: true })
      )
    ).toBe(false);
    expect(
      isSessionWaitingDecision(
        makeSession({ status: 'running', lifecycle_state: 'awaiting_input', need_decision: true })
      )
    ).toBe(false);
    // 带活跃子任务/跨岗协作（截图 2 涉事会话 bbea7c59 形态）-> 归运行中，绝不进待拍板
    expect(
      isSessionWaitingDecision(
        makeSession({
          status: 'done',
          lifecycle_state: 'awaiting_input',
          need_decision: false,
          has_running_worker: true,
          running_collab_count: 1,
        })
      )
    ).toBe(false);
    expect(
      isSessionWaitingDecision(
        makeSession({
          status: 'done',
          lifecycle_state: 'awaiting_input',
          need_decision: true,
          running_collab_count: 2,
        })
      )
    ).toBe(false);
    expect(
      isSessionWaitingDecision(
        makeSession({
          status: 'done',
          lifecycle_state: 'awaiting_input',
          need_decision: true,
          running_worker_count: 1,
        })
      )
    ).toBe(false);
    // 普通人类会话回合结束（awaiting_input + need_decision: false，如 waiting_reason=end_turn）-> 绝不误进待拍板
    expect(
      isSessionWaitingDecision(
        makeSession({
          status: 'done',
          lifecycle_state: 'awaiting_input',
          need_decision: false,
          waiting_reason: 'end_turn',
        })
      )
    ).toBe(false);
    expect(
      isSessionWaitingDecision(
        makeSession({ status: 'idle', lifecycle_state: 'awaiting_input', need_decision: true })
      )
    ).toBe(true);
    expect(
      isSessionWaitingDecision(
        makeSession({ status: 'done', lifecycle_state: 'completed', need_decision: true })
      )
    ).toBe(true);
  });

  it('普通 Markdown Mermaid 图块与纯展示图片网格（image-grid）绝不触发决策浮窗', () => {
    const session = makeSession({ title: 'Agy Conversation Next Tasks Debug', need_decision: false });
    const owner = { employeeId: 'frago-developer', sourceType: 'employee' as const };

    const flowchartTrigger = extractModalTriggerFromRecords({
      session,
      owner,
      yaml,
      records: [
        makeRecord({ id: 'u1', seq: 1, kind: 'user.say', payload: { text: '画个时序图解释根因' } }),
        makeRecord({
          id: 'a1',
          seq: 2,
          kind: 'agent.say',
          payload: { text: '如下：\n```mermaid\nsequenceDiagram\nA->>B: send\n```' },
        }),
      ],
    });
    expect(flowchartTrigger).toBeNull();

    const imgGridJson = JSON.stringify({
      frago_ui_component: 'image-grid',
      data: {
        type: 'image-grid',
        title: '视觉方案三选一',
        images: [{ src: 'https://example.com/a.png', name: 'a.png' }],
      },
    });
    const imgTrigger = extractModalTriggerFromRecords({
      session,
      owner,
      yaml,
      records: [
        makeRecord({ id: 'u1', seq: 1, kind: 'user.say', payload: { text: '出图' } }),
        makeRecord({ id: 't1', seq: 2, kind: 'tool.result', payload: { body: imgGridJson, status: 'ok' } }),
      ],
    });
    expect(imgTrigger).toBeNull();
  });

  it('超时重排轮次耗尽判定（hasExhaustedTimeoutRound）可终止多员工队列死循环', () => {
    const mkItem = (id: string, requeuedCount: number): EmployeeModalQueueItem => ({
      id,
      employeeId: `emp-${id}`,
      sessionId: `s-${id}`,
      sessionTitle: `会话 ${id}`,
      recordId: `r-${id}`,
      sourceType: 'employee',
      triggerKind: 'stop_card',
      isLastStopCard: true,
      title: `问题 ${id}`,
      description: '',
      requeuedCount,
      enqueuedAt: 1,
    });

    expect(hasExhaustedTimeoutRound([])).toBe(false);
    expect(hasExhaustedTimeoutRound([mkItem('1', 0), mkItem('2', 0)])).toBe(false);
    expect(hasExhaustedTimeoutRound([mkItem('1', EMQ_MAX_TIMEOUT_REQUEUE), mkItem('2', 0)])).toBe(false);
    expect(
      hasExhaustedTimeoutRound([
        mkItem('1', EMQ_MAX_TIMEOUT_REQUEUE),
        mkItem('2', EMQ_MAX_TIMEOUT_REQUEUE),
      ])
    ).toBe(true);
  });

  it('FIFO 队列状态机与严格入队守卫、重排、优先检视及 SVG 自减圆环计算正确', () => {
    const mkItem = (id: string, employeeId: string, isLastStopCard = true): EmployeeModalQueueItem => ({
      id,
      employeeId,
      sessionId: `s-${id}`,
      sessionTitle: `会话 ${id}`,
      recordId: `r-${id}`,
      sourceType: 'employee',
      triggerKind: 'stop_card',
      isLastStopCard,
      title: `问题 ${id}`,
      description: '',
      requeuedCount: 0,
      enqueuedAt: 1,
    });

    // 非最后 stop 卡片禁止入队
    let q: EmployeeModalQueueItem[] = [];
    q = enqueueModalItem(q, mkItem('bad', 'emp-bad', false));
    expect(q).toHaveLength(0);

    // 正常 FIFO 入队与去重
    q = enqueueModalItem(q, mkItem('1', 'emp-a'));
    q = enqueueModalItem(q, mkItem('2', 'emp-b'));
    q = enqueueModalItem(q, mkItem('1', 'emp-a'));
    expect(q.map((x) => x.employeeId)).toEqual(['emp-a', 'emp-b']);

    // 超时排回队尾并递增 requeuedCount
    q = requeueItemToTail(q, '1');
    expect(q.map((x) => x.employeeId)).toEqual(['emp-b', 'emp-a']);
    expect(q[1].requeuedCount).toBe(1);

    // 优先检视
    q = promoteEmployeeToHead(q, 'emp-a');
    expect(q.map((x) => x.employeeId)).toEqual(['emp-a', 'emp-b']);

    // 决策移出
    q = removeModalItem(q, '1');
    expect(q.map((x) => x.employeeId)).toEqual(['emp-b']);

    // 自减 SVG 圆环快照
    const half = computeCountdownRing(60_000, 120, false);
    expect(half.remSec).toBe(60);
    expect(half.ratio).toBeCloseTo(0.5, 4);
    expect(half.dashOffset).toBeCloseTo(EMQ_RING_C * 0.5, 2);
    expect(half.isUrgent).toBe(false);

    const urgent = computeCountdownRing(15_000, 120, false);
    expect(urgent.isUrgent).toBe(true);

    const stopped = computeCountdownRing(15_000, 120, true);
    expect(stopped.ratio).toBe(1);
    expect(stopped.dashOffset).toBe(0);
    expect(stopped.isUrgent).toBe(false);

    expect(extractLastMermaidBlock('```mermaid\ngraph TD\nX-->Y\n```')).toBe('graph TD\nX-->Y');
  });
});
