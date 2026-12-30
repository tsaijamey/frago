/**
 * osV2RightAsideDecisions.test.tsx — PM-RELEASE-20261229-RIGHT-ASIDE-DECISIONS-S2
 *
 * 端到端前端回归套件：
 * 1. 移除 WebUI 2.0 L3 右侧「Summary / 摘要」卡片并补通主区「Progress / 进展」页签；
 * 2. 右侧顶部「待确认决策」公共区全部边界态（溢出 5→3、总 3 含 current 仅示 2、仅 current 有卡整块隐藏、
 *    全站 0 条整块隐藏、严格最老升序与自动递补、纯导流不在右侧作答）；
 * 3. 点击公共区直达目标会话、自动切回「对话 (Talk)」页签并滚动定位高亮目标未答决策卡；
 * 4. 4 处消退与锁定提示修复：
 *    - L3 完整尾页（full_tail）流内已答硬护栏压制陈旧 Needs Decision；
 *    - 实时切片（session_updated）毫秒级消退 L3 顶栏徽标与右侧公共区；
 *    - selectSendTrails 拆解 settled 与 steps.answered 语义，消除提前亮 ✓ Answered 与 inFlight 早死；
 *    - applyRecordsSnapshot 核销 decision_answer 落盘即刻触发收件箱刷新与监听回调；
 *    - Composer 空队列且无直发失败 serverBlockReason 时不裸显 inject_locked 提示条；
 *    - SessionSyncEngine 周期巡检对 inject_locked / running 会话自动触发对账自清。
 */

import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import i18n from '@/i18n';
import type { DecisionInboxItem } from '@/types/api';
import type { WorkbenchSession } from '@/hooks/useWorkbenchSessions';
import { trailSettled, type WorkbenchRecord } from '@/hooks/useWorkbenchRecords';
import type { EmployeePost } from '@/hooks/useEmployees';
import { selectSendTrails } from '@/selectors/sessionWorkbenchSelectors';
import {
  subscribeDecisionAnswerLanded,
  useSessionLedgerStore,
} from '@/stores/sessionLedgerStore';
import { SessionSyncEngine } from '@/services/sessionSyncEngine';
import Composer from '@/components/sessionWorkbench/Composer';
import OsV2TaskFocusCanvas from '../OsV2TaskFocusCanvas';

beforeAll(async () => {
  await i18n.changeLanguage('zh');
});

const NOW_MS = 1_798_520_000_000;
const NOW_SEC = Math.floor(NOW_MS / 1000);
const CUR_SID = 'sess-current-1111';
const OLD1_SID = 'sess-oldest-1';
const OLD2_SID = 'sess-oldest-2';
const OLD3_SID = 'sess-oldest-3';
const OLD4_SID = 'sess-oldest-4';
const OLD5_SID = 'sess-oldest-5';

const mockRecordsBySid = vi.hoisted(() => ({}) as Record<string, WorkbenchRecord[]>);
const mockObserverBySid = vi.hoisted(
  () =>
    ({}) as Record<
      string,
      {
        status: string;
        anchor?: string;
        phase_goal?: string;
        tail?: { text: string; kind?: string };
        happened?: string[];
        tasks?: Array<{
          id: string;
          title: string;
          status: 'doing' | 'waiting' | 'done';
          actor?: string;
          conclusion?: string;
        }>;
      }
    >
);

vi.mock('@/hooks/useWorkbenchRecords', async (importOriginal) => ({
  ...(await importOriginal<Record<string, unknown>>()),
  useWorkbenchRecords: (sid: string | null) => ({
    records: (sid && mockRecordsBySid[sid]) || [],
    recordsSessionId: sid,
    loading: false,
    loadingOlder: false,
    hasOlder: false,
    error: null,
    loadOlder: async () => {},
    reload: async () => {},
    awaitingAgent: false,
    outbound: [],
    deliveredAt: null,
    trails: [],
  }),
}));

vi.mock('@/hooks/useSessionQueue', () => ({
  useSessionQueue: () => ({
    items: [],
    blockedByCard: false,
    queueSuspended: false,
    blockReason: null,
    resuming: false,
    enqueue: vi.fn(),
    remove: vi.fn(),
    move: vi.fn(),
    resume: vi.fn(),
    reload: vi.fn(),
  }),
}));

vi.mock('@/hooks/useCallbackInbox', () => ({
  useCallbackInbox: () => ({
    inbox: { count: 0, items: [], blocked_reason: null },
    reload: vi.fn(),
  }),
}));

vi.mock('@/hooks/useSessionDispatches', () => ({
  useSessionDispatches: () => ({
    dispatches: {
      session_id: '',
      dispatch_rev: 0,
      active_count: 0,
      awaiting_decision_count: 0,
      stalled_count: 0,
      failed_count: 0,
      completed_count: 0,
      items: [],
    },
    reload: vi.fn(),
    stopChildSession: vi.fn(),
  }),
}));

vi.mock('@/hooks/useSessionChildren', () => ({
  useSessionChildren: () => ({
    data: null,
    loading: false,
    reload: vi.fn(),
  }),
}));

vi.mock('@/hooks/useSessionObserver', () => ({
  useSessionObserver: (sid: string | null) => ({
    state: (sid && mockObserverBySid[sid]) || null,
    loading: false,
    error: null,
    reload: vi.fn(),
  }),
}));

vi.mock('@/hooks/useSessionFiles', () => ({
  useSessionFiles: () => ({
    files: [],
    loading: false,
    error: null,
    ensure: vi.fn(),
    reload: vi.fn(),
  }),
}));

vi.mock('@/hooks/useAgentClients', async (importOriginal) => ({
  ...(await importOriginal<Record<string, unknown>>()),
  useDisabledHarnesses: () => [] as string[],
}));

vi.mock('@/api', async (importOriginal) => ({
  ...(await importOriginal<Record<string, unknown>>()),
  getSessionMarks: vi.fn().mockResolvedValue({ version: 1, marks: [] }),
  putSessionMarks: vi.fn().mockResolvedValue({ version: 1, marks: [] }),
  revealSessionPath: vi.fn().mockResolvedValue(undefined),
}));

function makeSession(id: string, over: Partial<WorkbenchSession> = {}): WorkbenchSession {
  return {
    session_id: id,
    family: 'agy',
    title: `会话 ${id}`,
    directory: '/Users/frago/Repos/frago',
    created_at: NOW_MS - 3600_000,
    last_active_at: NOW_MS - 60_000,
    last_reply_at: NOW_MS - 60_000,
    agent_paths: [],
    status: 'done',
    digest_done: null,
    digest_stuck: null,
    origin: 'human',
    parent_session_id: null,
    ...over,
  };
}

function makeDecisionItem(
  sessionId: string,
  title: string,
  cardCreatedAtSec: number,
  over: Partial<DecisionInboxItem> = {}
): DecisionInboxItem {
  return {
    proposal_id: `session:${sessionId}`,
    dedup_key: `session:${sessionId}`,
    source: 'session',
    source_label: '会话',
    action_type: 'single-choice',
    risk: 'low',
    risk_label: '低',
    irreversible: false,
    title,
    summary: title,
    why: '',
    skip_reason: '',
    impact_scope: '',
    evidence: '',
    options: [
      { key: 'A', label: '确认', effect: '继续执行', recommended: true },
      { key: 'B', label: '取消', effect: '暂缓执行' },
    ],
    recommended: 'A',
    selected_opt: null,
    draft: null,
    suggestion: null,
    session_id: sessionId,
    session_title: `任务 ${sessionId}`,
    schedule_id: null,
    schedule_name: null,
    employee_id: 'frago-developer',
    employee_name: 'frago Developer',
    employee_color: null,
    status: 'pending',
    ttl_hours: null,
    created_at: cardCreatedAtSec,
    card_created_at: cardCreatedAtSec,
    card_record_id: `card-${sessionId}`,
    card_record_ids: [`card-${sessionId}`],
    pending_card_count: 1,
    is_navigable_session: true,
    updated_at: cardCreatedAtSec,
    last_seen_at: cardCreatedAtSec,
    expires_at: null,
    occurrence_count: 1,
    last_reversible_from_state: null,
    resolution: null,
    ...over,
  };
}

const EMPLOYEE_MAP = new Map<string, EmployeePost>([
  [
    'frago-developer',
    {
      member_post_id: 'frago-developer',
      title: 'frago Developer',
      role_type: 'execution',
      cwd: '/Users/frago/Repos/frago',
    } as unknown as EmployeePost,
  ],
  [
    'macos-cleaner',
    {
      member_post_id: 'macos-cleaner',
      title: 'macOS 存储与内存清理专家',
      role_type: 'execution',
      cwd: '/Users/frago',
    } as unknown as EmployeePost,
  ],
]);

beforeEach(() => {
  useSessionLedgerStore.getState().reset();
  for (const k of Object.keys(mockRecordsBySid)) delete mockRecordsBySid[k];
  for (const k of Object.keys(mockObserverBySid)) delete mockObserverBySid[k];
});

afterEach(() => {
  useSessionLedgerStore.getState().reset();
  vi.restoreAllMocks();
});

describe('WebUI 2.0 L3 右侧待确认决策公共区与 Progress 补通', () => {
  it('溢出态（全站 6 含 current -> 其余 5）：移除右侧 Summary、显示最老前 3、计数为 5、含溢出尾注、无内联作答按钮', () => {
    const items = [
      makeDecisionItem(OLD4_SID, '第四老待确认问题', NOW_SEC - 1800),
      makeDecisionItem(CUR_SID, '当前会话问题（绝不出现在右侧）', NOW_SEC - 9000),
      makeDecisionItem(OLD2_SID, '第二老待确认问题', NOW_SEC - 7200, {
        employee_id: 'macos-cleaner',
        employee_name: 'macOS 存储与内存清理专家',
      }),
      makeDecisionItem(OLD5_SID, '第五老待确认问题', NOW_SEC - 600),
      makeDecisionItem(OLD1_SID, '最老待确认问题（2 天前）', NOW_SEC - 172_800),
      makeDecisionItem(OLD3_SID, '第三老待确认问题（独立会话）', NOW_SEC - 3600, {
        employee_id: null,
        employee_name: null,
      }),
    ];
    mockRecordsBySid[CUR_SID] = [
      {
        id: 'cur-rec-1',
        session_id: CUR_SID,
        group_id: null,
        seq: 1,
        ts: NOW_MS - 10_000,
        kind: 'agent.say',
        agent_path: [],
        payload: { text: '当前会话正在等待最终确认。' },
        raw_available: false,
      },
    ];
    mockObserverBySid[CUR_SID] = {
      status: 'active',
      anchor: '主区 Progress 补通目标锚点',
      phase_goal: '主区 Progress 补通目标锚点',
      tail: { kind: 'now', text: '正在等待阶段二验收' },
      happened: ['已完成右侧摘要移除'],
      tasks: [
        {
          id: 'T-01',
          title: '补通主区进展页签观察者透传',
          status: 'done',
          actor: '前端开发者',
          conclusion: '单路观察者透传已打通',
        },
      ],
    };

    const onOpenPending = vi.fn();
    render(
      <div className="osv2-shell">
        <OsV2TaskFocusCanvas
          sessionId={CUR_SID}
          session={makeSession(CUR_SID, { need_decision: true })}
          siblingSessions={[]}
          isIndependent={false}
          pendingDecisionItems={items}
          employeeById={EMPLOYEE_MAP}
          onSelectSibling={vi.fn()}
          onOpenPendingDecision={onOpenPending}
        />
      </div>
    );

    // 1. 彻底移除右侧 Summary 卡
    expect(screen.queryByTestId('v2-l3-observer-card')).toBeNull();

    // 2. 右侧公共区仅展示排除 current 后最老前 3 条，计数胶囊为 5
    const card = screen.getByTestId('v2-l3-pending-decisions-card');
    expect(screen.getByTestId('v2-l3-pending-decisions-count').textContent).toBe('5');
    expect(screen.getByTestId('v2-l3-pending-decisions-order').textContent).toContain('最老前 3');

    const item0 = screen.getByTestId('v2-l3-pending-decision-item-0');
    const item1 = screen.getByTestId('v2-l3-pending-decision-item-1');
    const item2 = screen.getByTestId('v2-l3-pending-decision-item-2');
    expect(screen.queryByTestId('v2-l3-pending-decision-item-3')).toBeNull();

    expect(item0.getAttribute('data-session-id')).toBe(OLD1_SID);
    expect(item1.getAttribute('data-session-id')).toBe(OLD2_SID);
    expect(item2.getAttribute('data-session-id')).toBe(OLD3_SID);
    expect(card.textContent).not.toContain('当前会话问题');
    expect(screen.getByTestId('v2-l3-pending-decisions-overflow').textContent).toContain('另有 2 条更晚待确认');

    // 3. 公共区仅导流，点击后透传目标条目（含 card_record_id）
    fireEvent.click(item0);
    expect(onOpenPending).toHaveBeenCalledTimes(1);
    expect(onOpenPending.mock.calls[0][0].session_id).toBe(OLD1_SID);
    expect(onOpenPending.mock.calls[0][0].card_record_id).toBe(`card-${OLD1_SID}`);

    // 4. 切主区「进展」页签可完整看到旁路观察者内容（目标锚点 + 事项总控表）
    fireEvent.click(screen.getByTestId('lens-watcher'));
    const mainText = screen.getByTestId('v2-l3-main').textContent ?? '';
    expect(mainText).toContain('主区 Progress 补通目标锚点');
    expect(mainText).toContain('补通主区进展页签观察者透传');
  });

  it('临界态（总 3 含 current -> 仅列其余 2 条，无溢出尾注）与实时消退递补', () => {
    const items = [
      makeDecisionItem(CUR_SID, '当前会话卡', NOW_SEC - 100),
      makeDecisionItem(OLD1_SID, '最老卡 1', NOW_SEC - 7200),
      makeDecisionItem(OLD2_SID, '次老卡 2', NOW_SEC - 3600),
    ];

    render(
      <div className="osv2-shell">
        <OsV2TaskFocusCanvas
          sessionId={CUR_SID}
          session={makeSession(CUR_SID)}
          siblingSessions={[]}
          isIndependent={false}
          pendingDecisionItems={items}
          employeeById={EMPLOYEE_MAP}
          onSelectSibling={vi.fn()}
        />
      </div>
    );

    expect(screen.getByTestId('v2-l3-pending-decisions-count').textContent).toBe('2');
    expect(screen.getByTestId('v2-l3-pending-decisions-order').textContent).toContain('最老优先');
    expect(screen.getByTestId('v2-l3-pending-decision-item-0').getAttribute('data-session-id')).toBe(
      OLD1_SID
    );
    expect(screen.getByTestId('v2-l3-pending-decision-item-1').getAttribute('data-session-id')).toBe(
      OLD2_SID
    );
    expect(screen.queryByTestId('v2-l3-pending-decision-item-2')).toBeNull();
    expect(screen.queryByTestId('v2-l3-pending-decisions-overflow')).toBeNull();

    // 实时通道收到 OLD1_SID 已作答（running: true, needDecision: false）-> 立即从右侧公共区消退，剩余 1 条
    act(() => {
      useSessionLedgerStore.getState().applyRuntimeSnapshot(OLD1_SID, {
        running: true,
        needDecision: false,
        status: 'running',
        realtimeUpdatedAtMs: Date.now(),
      });
    });

    expect(screen.getByTestId('v2-l3-pending-decisions-count').textContent).toBe('1');
    expect(screen.getByTestId('v2-l3-pending-decision-item-0').getAttribute('data-session-id')).toBe(
      OLD2_SID
    );
  });

  it('空态隐藏（仅 current 有卡或全站 0 条）：整块收起零占位，文件卡自然顶上首位', () => {
    const { rerender } = render(
      <div className="osv2-shell">
        <OsV2TaskFocusCanvas
          sessionId={CUR_SID}
          session={makeSession(CUR_SID, { need_decision: true })}
          siblingSessions={[]}
          isIndependent={false}
          pendingDecisionItems={[makeDecisionItem(CUR_SID, '仅当前会话有卡', NOW_SEC - 120)]}
          employeeById={EMPLOYEE_MAP}
          onSelectSibling={vi.fn()}
        />
      </div>
    );

    expect(screen.queryByTestId('v2-l3-pending-decisions-card')).toBeNull();
    const aside = screen.getByTestId('v2-l3-aside');
    expect(aside.firstElementChild?.getAttribute('data-testid')).toBe('v2-l3-files-card');

    // 全站 0 条同样隐藏
    rerender(
      <div className="osv2-shell">
        <OsV2TaskFocusCanvas
          sessionId={CUR_SID}
          session={makeSession(CUR_SID)}
          siblingSessions={[]}
          isIndependent={false}
          pendingDecisionItems={[]}
          employeeById={EMPLOYEE_MAP}
          onSelectSibling={vi.fn()}
        />
      </div>
    );
    expect(screen.queryByTestId('v2-l3-pending-decisions-card')).toBeNull();
  });

  it('点击跳转携带 decisionJumpTarget 时自动从 Progress 切回 Talk 并滚动高亮目标未答决策卡', async () => {
    const cardRecord: WorkbenchRecord = {
      id: 'rec-target-card',
      session_id: OLD1_SID,
      group_id: null,
      seq: 10,
      ts: NOW_MS - 30_000,
      kind: 'agent.say',
      agent_path: [],
      payload: {
        text: [
          '请确认以下变更：',
          '```answer-needed-by-human',
          'type: single-choice',
          'question: 是否继续执行阶段二合流？',
          'options:',
          '  - key: A',
          '    label: 立即合流',
          '    effect: 推进前端与后端同步验收',
          '    recommended: true',
          '```',
        ].join('\n'),
      },
      raw_available: false,
    };
    mockRecordsBySid[OLD1_SID] = [cardRecord];
    mockObserverBySid[OLD1_SID] = {
      status: 'active',
      anchor: '阶段二合流目标',
      phase_goal: '阶段二合流目标',
    };

    const scrollIntoViewMock = vi.fn();
    Element.prototype.scrollIntoView = scrollIntoViewMock;

    const { rerender } = render(
      <div className="osv2-shell">
        <OsV2TaskFocusCanvas
          sessionId={OLD1_SID}
          session={makeSession(OLD1_SID, { need_decision: true })}
          siblingSessions={[]}
          isIndependent={false}
          onSelectSibling={vi.fn()}
        />
      </div>
    );

    // 先手动切到 Progress 页签
    fireEvent.click(screen.getByTestId('lens-watcher'));
    expect(screen.getByTestId('v2-l3-main').textContent).toContain('阶段二合流目标');

    // 触发外部公共区点击跳转定位
    rerender(
      <div className="osv2-shell">
        <OsV2TaskFocusCanvas
          sessionId={OLD1_SID}
          session={makeSession(OLD1_SID, { need_decision: true })}
          siblingSessions={[]}
          isIndependent={false}
          decisionJumpTarget={{ recordId: 'rec-target-card', at: Date.now() }}
          onSelectSibling={vi.fn()}
        />
      </div>
    );

    await waitFor(() => {
      const cardEl = document.querySelector<HTMLElement>('[data-testid="decision-card"]');
      expect(cardEl).not.toBeNull();
      expect(cardEl?.classList.contains('is-jumped')).toBe(true);
    });
    expect(scrollIntoViewMock).toHaveBeenCalled();
  });
});

describe('4 处决策滞留与锁定提示前端根因修复验证', () => {
  it('L3 完整尾页（full_tail）流内已答硬护栏：即便列表快照滞留 need_decision: true，顶栏徽标不再误显 Needs Decision', () => {
    const records: WorkbenchRecord[] = [
      {
        id: 'r-card',
        session_id: CUR_SID,
        group_id: null,
        seq: 46,
        ts: NOW_MS - 120_000,
        kind: 'agent.say',
        agent_path: [],
        payload: {
          text: '请确认：\n```answer-needed-by-human\ntype: single-choice\nquestion: 继续？\n```',
        },
        raw_available: false,
      },
      {
        id: 'r-ans',
        session_id: CUR_SID,
        group_id: null,
        seq: 47,
        ts: NOW_MS - 60_000,
        kind: 'user.say',
        agent_path: [],
        payload: { text: '【answer】A · 确认 —— 继续推进' },
        raw_available: false,
      },
    ];
    mockRecordsBySid[CUR_SID] = records;
    useSessionLedgerStore.getState().applyRecordsSnapshot(CUR_SID, records, {
      reset: true,
      hasOlder: false,
      windowKind: 'full_tail',
    });

    render(
      <div className="osv2-shell">
        <OsV2TaskFocusCanvas
          sessionId={CUR_SID}
          session={makeSession(CUR_SID, {
            status: 'done',
            lifecycle_state: 'awaiting_input',
            need_decision: true,
          })}
          siblingSessions={[]}
          isIndependent={false}
          onSelectSibling={vi.fn()}
        />
      </div>
    );

    expect(screen.queryByTestId('v2-l3-decision-badge')).toBeNull();
  });

  it('selectSendTrails 拆解 settled 与 steps.answered：user.say 落盘仅亮 in_the_session，不提前亮 Answered 也不让 inFlight 早死', () => {
    const store = useSessionLedgerStore.getState();
    const submitAt = NOW_MS - 5_000;
    store.addOptimisticIntent({
      clientIntentId: 'intent-dec-1',
      sessionId: CUR_SID,
      kind: 'decision_answer',
      text: '【answer】A · 确认 —— 推进阶段二',
      lifecycleState: 'in_flight',
      baselineRecordMaxSeq: 46,
      recordId: 'r-card',
      createdAt: submitAt,
      updatedAt: submitAt,
    });

    // user.say 落盘核销 intent -> state === 'settled'，此时尚无终答 agent.say
    const landedRecords: WorkbenchRecord[] = [
      {
        id: 'r-user-47',
        session_id: CUR_SID,
        group_id: null,
        seq: 47,
        ts: submitAt + 1_000,
        kind: 'user.say',
        agent_path: [],
        payload: { text: '【answer】A · 确认 —— 推进阶段二' },
        raw_available: false,
      },
      {
        id: 'r-tool-48',
        session_id: CUR_SID,
        group_id: null,
        seq: 48,
        ts: submitAt + 2_000,
        kind: 'tool.call',
        agent_path: [],
        payload: { tool_name: 'read_file', call_id: 'c1' },
        raw_available: false,
      },
    ];

    const landedEvents: Array<{ sessionId: string; intentIds: string[] }> = [];
    const unsub = subscribeDecisionAnswerLanded((ev) => landedEvents.push(ev));
    const versionBefore = useSessionLedgerStore.getState().decisionInboxVersion;

    const snapRes = store.applyRecordsSnapshot(CUR_SID, landedRecords, {
      reset: true,
      hasOlder: false,
      windowKind: 'full_tail',
    });
    unsub();

    // 缺陷 F3 修复：落盘核销立即触发 decisionInboxVersion 递增与监听回调，不等 180s 发送响应
    expect(snapRes.settledDecisionIntentIds).toEqual(['intent-dec-1']);
    expect(useSessionLedgerStore.getState().decisionInboxVersion).toBe(versionBefore + 1);
    expect(landedEvents).toEqual([{ sessionId: CUR_SID, intentIds: ['intent-dec-1'] }]);

    // 缺陷 F1 修复：仅亮 in_the_session 与 picked_up，严禁提前点亮 steps.answered；trailSettled 保持 false 保活 inFlight
    const entryMid = useSessionLedgerStore.getState().sessionsById[CUR_SID];
    const trailsMid = selectSendTrails(entryMid, submitAt + 10_000);
    expect(trailsMid).toHaveLength(1);
    expect(trailsMid[0].steps.in_the_session).toBeDefined();
    expect(trailsMid[0].steps.picked_up).toBeDefined();
    expect(trailsMid[0].steps.answered).toBeUndefined();
    expect(trailSettled(trailsMid[0])).toBe(false);

    // 直到 Agent 产出终答 agent.say 才点亮 steps.answered 并结清 trailSettled
    store.applyRecordsSnapshot(
      CUR_SID,
      [
        {
          id: 'r-say-49',
          session_id: CUR_SID,
          group_id: null,
          seq: 49,
          ts: submitAt + 15_000,
          kind: 'agent.say',
          agent_path: [],
          payload: { text: '已完成阶段二全部改动并验证通过。' },
          raw_available: false,
        },
      ],
      { reset: false }
    );
    const entryDone = useSessionLedgerStore.getState().sessionsById[CUR_SID];
    const trailsDone = selectSendTrails(entryDone, submitAt + 16_000);
    expect(trailsDone[0].steps.answered).toBe(submitAt + 15_000);
    expect(trailSettled(trailsDone[0])).toBe(true);
  });

  it('Composer 空队列不裸显 inject_locked，且队列非空时照常显示；SessionSyncEngine 周期巡检自动对账清除 inject_locked', async () => {
    // 1. 空队列 + queueBlockReason === 'inject_locked' -> 不渲染 composer-server-block-reason
    const { rerender } = render(
      <Composer
        sessionId={CUR_SID}
        family="agy"
        running
        onSent={vi.fn()}
        queueItems={[]}
        queueBlockReason="inject_locked"
      />
    );
    expect(screen.queryByTestId('composer-server-block-reason')).toBeNull();

    // 2. 队列非空 + queueBlockReason === 'inject_locked' -> 正常提示
    rerender(
      <Composer
        sessionId={CUR_SID}
        family="agy"
        running
        onSent={vi.fn()}
        queueItems={[
          { id: 'q-1', text: '排队消息', skills: [], attachments: 0, created_at: NOW_MS },
        ]}
        queueBlockReason="inject_locked"
      />
    );
    expect(screen.getByTestId('composer-server-block-reason')).not.toBeNull();

    // 3. SessionSyncEngine.runPeriodicSweep 对空队列但残留 inject_locked 的会话执行周期对账自清
    const store = useSessionLedgerStore.getState();
    store.setActiveSession(CUR_SID);
    store.applyQueueSnapshot(CUR_SID, {
      items: [],
      queueRev: 1,
      blockReason: 'inject_locked',
      allowUnversioned: false,
    });

    const engine = new SessionSyncEngine();
    const reconSpy = vi
      .spyOn(engine, 'reconcileSessionIdsWithStatus')
      .mockResolvedValue('ok');
    await engine.runPeriodicSweep(Date.now());
    expect(reconSpy).toHaveBeenCalledTimes(1);
    expect(reconSpy.mock.calls[0][0]).toContain(CUR_SID);
  });

  it('7 天历史会话（不在 24h rawSessionById 中）通过 session_updated / 实时切片即时消退并递补第 4 老卡片，且不被陈旧 15s 列表轮询倒盖', () => {
    const oldHistorySid = 'sess-history-5days-ago';
    const cardCreatedSec = NOW_SEC - 5 * 86400;
    const items = [
      makeDecisionItem(oldHistorySid, '5 天前历史会话待拍板', cardCreatedSec),
      makeDecisionItem(OLD2_SID, '第 2 老待拍板', NOW_SEC - 7200),
      makeDecisionItem(OLD3_SID, '第 3 老待拍板', NOW_SEC - 3600),
      makeDecisionItem(OLD4_SID, '第 4 老待拍板（待递补）', NOW_SEC - 1800),
    ];

    render(
      <div className="osv2-shell">
        <OsV2TaskFocusCanvas
          sessionId={CUR_SID}
          session={makeSession(CUR_SID)}
          siblingSessions={[]}
          isIndependent={false}
          pendingDecisionItems={items}
          rawSessionById={new Map()}
          employeeById={EMPLOYEE_MAP}
          onSelectSibling={vi.fn()}
        />
      </div>
    );

    expect(screen.getByTestId('v2-l3-pending-decisions-count').textContent).toBe('4');
    expect(screen.getByTestId('v2-l3-pending-decision-item-0').getAttribute('data-session-id')).toBe(
      oldHistorySid
    );

    // 模拟后端通过 session_updated 下发轻量权威状态：oldHistorySid 已回复进入 running 且 need_decision: false
    const rtNow = Date.now();
    act(() => {
      useSessionLedgerStore.getState().applyRuntimeSnapshot(oldHistorySid, {
        running: true,
        needDecision: false,
        status: 'running',
        realtimeUpdatedAtMs: rtNow,
      });
    });

    // 即使随后 15s 列表轮询带回更早的陈旧快照，也不得倒盖已写入的鲜活实时态
    act(() => {
      useSessionLedgerStore.getState().applySessionListSummaries([
        {
          session_id: oldHistorySid,
          status: 'done',
          need_decision: true,
          last_active_at: rtNow - 30_000,
        },
      ]);
    });

    // 右侧公共区原历史条即时消退，第 4 老卡片自动递补进前 3，计数降为 3 且溢出尾注消失
    expect(screen.getByTestId('v2-l3-pending-decisions-count').textContent).toBe('3');
    expect(screen.getByTestId('v2-l3-pending-decision-item-0').getAttribute('data-session-id')).toBe(
      OLD2_SID
    );
    expect(screen.getByTestId('v2-l3-pending-decision-item-2').getAttribute('data-session-id')).toBe(
      OLD4_SID
    );
    expect(screen.queryByTestId('v2-l3-pending-decisions-overflow')).toBeNull();
  });
});
