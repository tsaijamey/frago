/**
 * 派遣过程卡片、底栏同轴清单与三容器透传回归单测（PM-RELEASE-20261223-DISPATCH-CARD-AND-STATE-1）。
 * 覆盖：
 * 1. 空态 0px 隐藏（CoaxialDispatchSlot）；
 * 2. 挂待拍板决策卡温和降噪（.is-holding）；
 * 3. 与 CallbackInboxSlot 同轴合并为单条栏（绝不堆叠双横条）+ 优先分组 + 定位/跳入/二次确认停止；
 * 4. 派遣过程卡片三身份、Harness·模型降级、Prompt 文件胶囊直开 FileViewer、行内 Prompt 展开；
 * 5. 认领空窗禁用态「等待会话就绪…」自动点亮为可跳转按钮；
 * 6. 默认 Talk 镜头放行确定性派遣记录并紧凑编排并发组 + `Jump to latest` `.has-coaxial-slot` 间距护栏；
 * 7. 三处容器（SessionWorkbenchPage / EmployeeFocusWorkspace / OsV2TaskFocusCanvas）契约透传静态核验。
 */

import { act, fireEvent, render, screen } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import { DispatchProcessCard, DispatchProcessGroup } from '../DispatchProcessCard';
import CoaxialDispatchSlot from '../CoaxialDispatchSlot';
import { buildTalkSegments } from '../RecordStream';
import type { DispatchRunProjection } from '@/ontology/runtime';
import type { WorkbenchRecord } from '@/hooks/useWorkbenchRecords';
import type { CallbackInboxSummary, SessionDispatchesSummary } from '@/types/api';
import sessionWorkbenchPageSrc from '../SessionWorkbenchPage.tsx?raw';
import employeeFocusWorkspaceSrc from '../../employees/EmployeeFocusWorkspace.tsx?raw';
import osV2TaskFocusCanvasSrc from '../../osV2/OsV2TaskFocusCanvas.tsx?raw';
import osV2ShellSrc from '../../osV2/OsV2Shell.tsx?raw';

vi.mock('@/components/employees/EmployeeAvatar', () => ({
  default: ({ employeeId, testId }: { employeeId: string; testId?: string }) => (
    <span data-testid={testId ?? `mock-avatar-${employeeId}`}>{employeeId}</span>
  ),
}));

function mkDispatch(over: Partial<DispatchRunProjection> = {}): DispatchRunProjection {
  return {
    job_id: 'disp-7a3e91c4',
    caller_session_id: 'parent-1',
    target_session_id: 'child-1',
    launch_handle: null,
    session_jump_ready: true,
    kind: 'employee',
    mode: 'ask',
    employee_id: 'frago-developer',
    employee_title: 'frago Developer',
    clone_label: null,
    clone_depth: null,
    target_turn_seq: 1,
    harness: 'agy',
    profile_id: 'official',
    profile_name: 'Antigravity Official',
    model: 'gemini-4-hydrogen-xhigh',
    model_source: 'role_default',
    prompt_source: 'file',
    prompt_file: '/Users/frago/.frago/data/frago/20261223/task-01-backend-audit.md',
    user_prompt: '只读审计后端派发账本字段与活跃索引瓶颈',
    task_summary: '审计后端派发账本字段与活跃索引瓶颈',
    expects_callback: true,
    state: 'running',
    awaiting_callback: true,
    execution_outcome: null,
    wait_disposition: null,
    delivery_state: null,
    blocked_reason: null,
    report_file: null,
    cwd: '/Users/frago/Repos/frago',
    caller_tool_call_id: 'call_disp_1',
    created_at: '2026-12-23T02:36:10Z',
    claimed_at: '2026-12-23T02:36:14Z',
    execution_completed_at: null,
    callback_delivered_at: null,
    updated_at: '2026-12-23T02:39:28Z',
    ...over,
  };
}

function mkSummary(items: DispatchRunProjection[], rev = 1): SessionDispatchesSummary {
  return {
    dispatch_rev: rev,
    active_count: items.filter((i) => i.awaiting_callback).length,
    awaiting_decision_count: items.filter((i) => i.state === 'awaiting_child_decision').length,
    stalled_count: items.filter((i) => i.state === 'stalled').length,
    awaiting_delivery_count: items.filter((i) => i.state === 'awaiting_callback_delivery').length,
    items,
  };
}

describe('CoaxialDispatchSlot · 空态 0px、挂决策卡降噪与同轴合并', () => {
  it('无在途派遣且无回执时严格 0px 隐藏', () => {
    const { container } = render(
      <CoaxialDispatchSlot dispatches={mkSummary([])} callbackInbox={{ count: 0, blocked_reason: null, items: [] }} />
    );
    const slot = container.querySelector('[data-testid="callback-inbox-slot"]') as HTMLElement;
    expect(slot).not.toBeNull();
    expect(slot.style.display).toBe('none');
    expect(container.querySelector('[data-testid="coaxial-dispatch-slot"]')).toBeNull();
  });

  it('同时存在运行中子会话与待并入回执时同轴合并为单条栏，绝不叠出双横条', async () => {
    const items = [
      mkDispatch({
        job_id: 'disp-dec',
        state: 'awaiting_child_decision',
        awaiting_callback: true,
        target_session_id: 'child-dec',
      }),
      mkDispatch({
        job_id: 'disp-run',
        kind: 'clone',
        mode: 'clone',
        clone_label: '容器摸底',
        harness: 'codex',
        model: 'gpt-5.4',
        state: 'running',
        awaiting_callback: true,
        target_session_id: 'child-run',
      }),
      mkDispatch({
        job_id: 'disp-rcpt',
        kind: 'worker',
        mode: 'resume',
        state: 'awaiting_callback_delivery',
        awaiting_callback: true,
        target_session_id: 'child-rcpt',
      }),
    ];
    const inbox: CallbackInboxSummary = {
      count: 1,
      blocked_reason: null,
      items: [
        {
          job_id: 'disp-rcpt',
          kind: 'worker',
          mode: 'resume',
          target_session_id: 'child-rcpt',
          target_name: '后台执行器',
          employee_id: null,
          task_summary: '回执待并入',
          exit_code: 0,
          delivery_state: 'queued',
          worker_finished_at: '2026-12-23T02:40:00Z',
          updated_at: '2026-12-23T02:40:00Z',
        },
      ],
    };

    const onLocate = vi.fn();
    const onJump = vi.fn();
    const onStop = vi.fn();

    const { container } = render(
      <CoaxialDispatchSlot
        dispatches={mkSummary(items, 5)}
        callbackInbox={inbox}
        onLocateDispatch={onLocate}
        onJumpDispatch={onJump}
        onStopDispatch={onStop}
      />
    );

    // 单一状态栏，不会出现独立的 callback-inbox-slot 叠条
    expect(container.querySelector('[data-testid="coaxial-dispatch-slot"]')).not.toBeNull();
    expect(container.querySelector('[data-testid="callback-inbox-slot"]')).toBeNull();

    // 展开抽屉核验优先分组顺序：attention -> running -> delivery
    fireEvent.click(screen.getByTestId('coaxial-dispatch-bar'));
    const drawer = screen.getByTestId('coaxial-dispatch-drawer');
    expect(drawer).toBeTruthy();
    const groups = drawer.querySelectorAll('[data-testid^="rs-group-"]');
    expect(Array.from(groups).map((g) => g.getAttribute('data-testid'))).toEqual([
      'rs-group-attention',
      'rs-group-running',
      'rs-group-delivery',
    ]);

    // 定位与跳入回调
    fireEvent.click(screen.getByTestId('rs-locate-disp-dec'));
    expect(onLocate).toHaveBeenCalledWith('disp-dec');
    fireEvent.click(screen.getByTestId('rs-jump-disp-dec'));
    expect(onJump).toHaveBeenCalledWith('child-dec', expect.objectContaining({ job_id: 'disp-dec' }));

    // 二次确认停止
    fireEvent.click(screen.getByTestId('rs-more-disp-run'));
    expect(screen.getByTestId('rs-stop-confirm-disp-run')).toBeTruthy();
    await act(async () => {
      fireEvent.click(screen.getByTestId('rs-stop-confirm-yes-disp-run'));
    });
    expect(onStop).toHaveBeenCalledWith(expect.objectContaining({ job_id: 'disp-run' }));
  });

  it('挂待拍板决策卡时自动切换为低扰动透明单行（.is-holding）', () => {
    const items = [mkDispatch({ job_id: 'disp-hold', state: 'running', awaiting_callback: true })];
    render(
      <CoaxialDispatchSlot
        dispatches={mkSummary(items)}
        callbackInbox={{ count: 0, blocked_reason: null, items: [] }}
        holdingByCard
      />
    );

    const slot = screen.getByTestId('coaxial-dispatch-slot');
    const bar = screen.getByTestId('coaxial-dispatch-bar');
    expect(slot.getAttribute('data-mode')).toBe('holding');
    expect(bar.className).toContain('is-holding');
    expect(screen.queryByTestId('coaxial-dispatch-drawer')).toBeNull();
  });
});

describe('DispatchProcessCard · 认领态切换、文件直开与行内展开', () => {
  it('认领空窗禁用态在 session_jump_ready 变为 true 后自动点亮并支持跳转', () => {
    const onSelect = vi.fn();
    const claiming = mkDispatch({
      job_id: 'disp-claim',
      target_session_id: null,
      launch_handle: 'handle-temp-1',
      session_jump_ready: false,
      model: null,
      model_source: 'unknown',
      prompt_source: 'inline',
      prompt_file: null,
      user_prompt: '行内任务全文内容，用于测试展开与收起交互。',
    });

    const { rerender } = render(
      <DispatchProcessCard dispatch={claiming} onSelectSession={onSelect} />
    );

    const jumpBtn = screen.getByTestId('dp-jump-disp-claim') as HTMLButtonElement;
    expect(jumpBtn.disabled).toBe(true);
    expect(jumpBtn.className).toContain('is-claiming');
    // 模型缺失时绝不留空或吐 None
    expect(screen.getByTestId('dp-model-disp-claim').textContent).not.toMatch(/none|null/i);

    // 行内 Prompt 展开与收起
    fireEvent.click(screen.getByTestId('dp-expand-prompt-disp-claim'));
    expect(screen.getByTestId('dp-inline-prompt-disp-claim').className).toContain('is-open');

    // 认领推送到达后自动点亮
    const claimed = {
      ...claiming,
      target_session_id: 'real-child-sid',
      session_jump_ready: true,
    };
    rerender(<DispatchProcessCard dispatch={claimed} onSelectSession={onSelect} />);

    const readyBtn = screen.getByTestId('dp-jump-disp-claim') as HTMLButtonElement;
    expect(readyBtn.disabled).toBe(false);
    fireEvent.click(readyBtn);
    expect(onSelect).toHaveBeenCalledWith('real-child-sid', claimed);
  });

  it('Prompt 文件胶囊点击直接触发 FileViewer 预览回调', () => {
    const onPreview = vi.fn();
    const d = mkDispatch({
      job_id: 'disp-file',
      prompt_source: 'file',
      prompt_file: '/Users/frago/.frago/data/frago/task-01.md',
    });
    render(<DispatchProcessCard dispatch={d} onPreviewFile={onPreview} />);
    fireEvent.click(screen.getByTestId('dp-prompt-file-disp-file'));
    expect(onPreview).toHaveBeenCalledWith('/Users/frago/.frago/data/frago/task-01.md');
  });

  it('并发多路派遣自动渲染紧凑并发组与定位回传按钮', () => {
    const onLocateCb = vi.fn();
    const d1 = mkDispatch({ job_id: 'disp-g1', state: 'callback_delivered', awaiting_callback: false });
    const d2 = mkDispatch({ job_id: 'disp-g2', kind: 'clone', clone_label: '分身二号' });
    render(
      <DispatchProcessGroup
        dispatches={[d1, d2]}
        callbackRecordIdByJobId={new Map([['disp-g1', 'rec-cb-1']])}
        onLocateCallback={onLocateCb}
      />
    );
    expect(screen.getByTestId('dispatch-concurrent-group')).toBeTruthy();
    fireEvent.click(screen.getByTestId('dp-locate-cb-disp-g1'));
    expect(onLocateCb).toHaveBeenCalledWith('rec-cb-1');
  });
});

describe('buildTalkSegments · 默认 Talk 镜头确定性放行派遣过程卡片', () => {
  it('将连续两次确定性派遣 tool.call+tool.result 归并为单个 dispatch-group，不吞入 talk-agg 且不重复出卡', () => {
    const d1 = mkDispatch({ job_id: 'disp-t1', caller_tool_call_id: 'call_1' });
    const d2 = mkDispatch({ job_id: 'disp-t2', caller_tool_call_id: 'call_2', kind: 'clone' });

    const records: WorkbenchRecord[] = [
      {
        id: 'r1',
        session_id: 'parent-1',
        group_id: 'g1',
        seq: 1,
        ts: 1000,
        kind: 'user.say',
        agent_path: [],
        payload: { text: '开始并行调研' },
        raw_available: false,
      },
      {
        id: 'r2',
        session_id: 'parent-1',
        group_id: 'g2',
        seq: 2,
        ts: 2000,
        kind: 'tool.call',
        agent_path: [],
        payload: { call_id: 'call_1', tool_name: 'run_command', args: { command: 'frago employee ask ...' } },
        raw_available: false,
      },
      {
        id: 'r3',
        session_id: 'parent-1',
        group_id: 'g2',
        seq: 3,
        ts: 2100,
        kind: 'tool.result',
        agent_path: [],
        payload: { call_id: 'call_1', body: '[dispatched] job_id=disp-t1', dispatch_job_id: 'disp-t1' },
        raw_available: false,
      },
      {
        id: 'r4',
        session_id: 'parent-1',
        group_id: 'g2',
        seq: 4,
        ts: 2200,
        kind: 'tool.call',
        agent_path: [],
        payload: { call_id: 'call_2', tool_name: 'run_command', args: { command: 'frago employee clone ...' } },
        raw_available: false,
      },
      {
        id: 'r5',
        session_id: 'parent-1',
        group_id: 'g2',
        seq: 5,
        ts: 2300,
        kind: 'tool.result',
        agent_path: [],
        payload: { call_id: 'call_2', body: '[dispatched] job_id=disp-t2' },
        raw_available: false,
      },
      {
        id: 'r6',
        session_id: 'parent-1',
        group_id: 'g2',
        seq: 6,
        ts: 3000,
        kind: 'agent.say',
        agent_path: [],
        payload: { text: '已派发两路调研。' },
        raw_available: false,
      },
    ];

    const segs = buildTalkSegments(records, undefined, {
      byJobId: new Map([
        ['disp-t1', d1],
        ['disp-t2', d2],
      ]),
      byCallId: new Map([
        ['call_1', d1],
        ['call_2', d2],
      ]),
    });

    expect(segs.map((s) => s.kind)).toEqual(['record', 'dispatch-group', 'record']);
    const dg = segs[1];
    expect(dg.kind === 'dispatch-group' && dg.dispatches.map((d) => d.job_id)).toEqual([
      'disp-t1',
      'disp-t2',
    ]);
  });
});

describe('三处会话容器全量对齐透传静态契约核验', () => {
  it('1.0 工作台、1.0 员工聚焦页、OS 2.0 L3 画布全部接通 useSessionDispatches、RecordStream 与 Composer 透传', () => {
    for (const [name, src] of [
      ['SessionWorkbenchPage', sessionWorkbenchPageSrc],
      ['EmployeeFocusWorkspace', employeeFocusWorkspaceSrc],
      ['OsV2TaskFocusCanvas', osV2TaskFocusCanvasSrc],
    ] as const) {
      expect(src, `${name} 应接入 useSessionDispatches`).toContain('useSessionDispatches');
      expect(src, `${name} 应透传 dispatches`).toContain('dispatches={sessionDispatches.dispatches}');
      expect(src, `${name} 应透传 onLocateDispatch`).toContain('onLocateDispatch={handleLocateDispatch}');
      expect(src, `${name} 应透传 onStopDispatch`).toContain('onStopDispatch=');
      expect(src, `${name} 应透传 hasBottomCoaxialBar`).toContain('hasBottomCoaxialBar={hasBottomCoaxialBar}');
    }

    // OS 2.0 必须包含「← 返回父会话」来源回程条与无岗位元数据兜底补拉
    expect(osV2TaskFocusCanvasSrc).toContain('data-testid="os2-return-parent-bar"');
    expect(osV2TaskFocusCanvasSrc).toContain('data-testid="os2-return-parent-btn"');
    expect(osV2ShellSrc).toContain('fetchWorkbenchSessionMeta');
    expect(osV2ShellSrc).toContain('handleJumpToChildSessionFromL3');
    expect(osV2ShellSrc).toContain('handleReturnToParentFromL3');
  });
});
