/**
 * Wave A · Top5 方案 5A + PM-RELEASE-20261222-V1-SESSION-LIST-NO-ERROR-V2 前端自动化回归测试。
 *
 * 覆盖：
 * 1. `sessionLifecycleOf()` 真实生命周期投影不变（tool_aborted / awaiting_input / completed / ordinary error）；
 * 2. UI 1.0 左栏 `SessionItem` 彻底去错标与去红点（人工/员工/定时任务均安静退回历史态），保留等待输入/拍板/运行中等活跃态；
 * 3. `RecordStream` 全部镜头下中断工具框自动展开与跨镜头定位，且默认对话流零顶部大红横幅、零末尾额外提示条；
 * 4. 页头 `resolveHeadLifecyclePill` 在中断态返回 null（不亮红胶囊也不冒充已完成）。
 */

import { beforeAll, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen } from '@testing-library/react';
import RecordStream from '../RecordStream';
import SessionItem, { sessionLifecycleOf } from '../SessionItem';
import type { WorkbenchRecord } from '@/hooks/useWorkbenchRecords';
import type { WorkbenchSession } from '@/hooks/useWorkbenchSessions';
import i18n from '@/i18n';

beforeAll(async () => {
  await i18n.changeLanguage('zh');
});

const NOOP = () => {};

function makeSession(over: Partial<WorkbenchSession> = {}): WorkbenchSession {
  return {
    session_id: 'sess-top5-demo',
    family: 'claude-code',
    title: 'Top5 工具中断验证会话',
    directory: '/Users/frago/Repos/frago',
    created_at: 1_753_800_000_000,
    last_active_at: 1_753_800_500_000,
    last_reply_at: 1_753_800_400_000,
    agent_paths: [],
    status: 'done',
    digest_done: '已完成前序检查',
    digest_stuck: null,
    origin: 'human',
    parent_session_id: null,
    lifecycle_state: 'completed',
    ...over,
  };
}

function makeRecord(
  over: Partial<WorkbenchRecord> & Pick<WorkbenchRecord, 'id' | 'seq' | 'kind'>
): WorkbenchRecord {
  return {
    session_id: 'sess-top5-demo',
    group_id: null,
    ts: 1_753_800_100_000,
    agent_path: [],
    payload: {},
    raw_available: true,
    ...over,
  };
}

describe('Wave A Top5 5A · sessionLifecycleOf & SessionItem 三态区隔', () => {
  it('tool_aborted=true 时即使底层 status 为 done/idle 也绝不被掩盖为 Completed', () => {
    const aborted = makeSession({
      status: 'done',
      lifecycle_state: 'error',
      tool_aborted: true,
      abort_reason: 'process_terminated_mid_turn',
    });
    const life = sessionLifecycleOf(aborted);
    expect(life).toEqual({
      key: 'error',
      label: 'Aborted (incomplete)',
      aborted: true,
    });
  });

  it('tool_aborted=true 但在新一轮 sending 时优先回到 Running', () => {
    const aborted = makeSession({
      status: 'error',
      lifecycle_state: 'error',
      tool_aborted: true,
    });
    expect(sessionLifecycleOf(aborted, { sending: true })).toEqual({
      key: 'running',
      label: 'Running',
    });
  });

  it('普通 error（非工具中断）保持向后兼容返回 Error', () => {
    const plainErr = makeSession({
      status: 'error',
      lifecycle_state: 'error',
      tool_aborted: false,
    });
    expect(sessionLifecycleOf(plainErr)).toEqual({
      key: 'error',
      label: 'Error',
    });
  });

  it('lifecycle_state=awaiting_input（无 DecisionCard/ForYou）不折叠为 Completed/Idle', () => {
    const waiting = makeSession({
      status: 'done',
      lifecycle_state: 'awaiting_input',
      tool_aborted: false,
    });
    expect(sessionLifecycleOf(waiting)).toEqual({
      key: 'waiting',
      label: 'Awaiting input',
    });
  });

  it('正常 completed 会话返回 Completed', () => {
    const done = makeSession({
      status: 'done',
      lifecycle_state: 'completed',
      tool_aborted: false,
    });
    expect(sessionLifecycleOf(done)).toEqual({
      key: 'completed',
      label: 'Completed',
    });
  });

  it('UI 1.0 左栏 SessionItem 彻底移除异常/中断红标与头像红点，保留等待输入/运行中等活跃态', () => {
    const abortEmpSession = makeSession({
      session_id: 's-abort-emp',
      status: 'error',
      lifecycle_state: 'error',
      tool_aborted: true,
      employee_id: 'recipe-builder',
      employee_title: '配方构建师',
    });
    const plainErrSession = makeSession({
      session_id: 's-err-human',
      status: 'error',
      lifecycle_state: 'error',
      tool_aborted: false,
    });
    const scheduleErrSession = makeSession({
      session_id: 's-err-cron',
      origin: 'schedule' as WorkbenchSession['origin'],
      status: 'error',
      lifecycle_state: 'error',
      employee_id: 'paper-pi',
      employee_title: '学术首席协调官',
    });
    const waitSession = makeSession({
      session_id: 's-wait',
      status: 'done',
      lifecycle_state: 'awaiting_input',
      tool_aborted: false,
    });
    const doneSession = makeSession({
      session_id: 's-done',
      status: 'done',
      lifecycle_state: 'completed',
      tool_aborted: false,
    });

    const { rerender, container } = render(
      <SessionItem
        session={abortEmpSession}
        selected={false}
        copied={false}
        onSelect={NOOP}
        onCopy={NOOP}
      />
    );
    expect(screen.queryByTestId('session-lifecycle')).toBeNull();
    expect(container.querySelector('.st-err')).toBeNull();
    expect(container.querySelector('.st-error')).toBeNull();
    expect(container.querySelector('[data-status-badge="completed"]')).toBeTruthy();
    expect(screen.getByTestId('session-status').textContent).not.toContain('异常中断');
    expect(screen.getByTestId('session-status').textContent).not.toContain('Aborted');
    expect(screen.getByTestId('session-status').textContent).toContain('配方构建师');

    rerender(
      <SessionItem
        session={plainErrSession}
        selected={false}
        copied={false}
        onSelect={NOOP}
        onCopy={NOOP}
      />
    );
    expect(screen.queryByTestId('session-lifecycle')).toBeNull();
    expect(screen.getByTestId('session-status').textContent).not.toContain('出错');
    expect(screen.getByTestId('session-status').textContent).not.toContain('Error');
    expect(screen.getByTestId('session-status').textContent?.trim().startsWith('·')).toBe(false);

    rerender(
      <SessionItem
        session={scheduleErrSession}
        selected={false}
        copied={false}
        onSelect={NOOP}
        onCopy={NOOP}
      />
    );
    expect(screen.queryByTestId('session-lifecycle')).toBeNull();
    expect(container.querySelector('.st-error')).toBeNull();
    expect(container.querySelector('[data-status-badge="completed"]')).toBeTruthy();

    rerender(
      <SessionItem
        session={waitSession}
        selected={false}
        copied={false}
        onSelect={NOOP}
        onCopy={NOOP}
      />
    );
    const waitChip = screen.getByTestId('session-lifecycle');
    expect(waitChip.getAttribute('data-lifecycle')).toBe('waiting');
    expect(waitChip.getAttribute('data-tool-aborted')).toBeNull();
    expect(waitChip.textContent).toContain('待你处理');

    rerender(
      <SessionItem
        session={doneSession}
        selected={false}
        copied={false}
        onSelect={NOOP}
        onCopy={NOOP}
      />
    );
    expect(screen.queryByTestId('session-lifecycle')).toBeNull();
  });

  it('主会话停在 awaiting_input 但名下有后台 worker 在跑时，右栏页头与左栏一致显示 running 而非等待输入；中断态页头不亮红标也不冒充完成', async () => {
    const { resolveHeadLifecyclePill } = await import('../SessionWorkbenchPage');
    const s = makeSession({
      status: 'done',
      lifecycle_state: 'awaiting_input',
      has_running_worker: true,
    });
    expect(sessionLifecycleOf(s).key).toBe('running');
    expect(
      resolveHeadLifecyclePill({
        selected: s,
        sessionRunning: false,
        isToolAborted: false,
        hasForYou: false,
      })
    ).toBe('running');

    const settled = makeSession({
      status: 'done',
      lifecycle_state: 'awaiting_input',
      has_running_worker: false,
    });
    expect(
      resolveHeadLifecyclePill({
        selected: settled,
        sessionRunning: false,
        isToolAborted: false,
        hasForYou: false,
      })
    ).toBe('wait');

    const aborted = makeSession({
      status: 'done',
      lifecycle_state: 'error',
      tool_aborted: true,
    });
    expect(
      resolveHeadLifecyclePill({
        selected: aborted,
        sessionRunning: false,
        isToolAborted: true,
        hasForYou: false,
      })
    ).toBeNull();
  });
});

describe('Wave A Top5 5A · RecordStream 中断工具行自动展开与跨镜头定位', () => {
  const abortRecords: WorkbenchRecord[] = [
    makeRecord({
      id: 'rec-u1',
      seq: 1,
      kind: 'user.say',
      payload: { text: '请帮我运行迁移脚本' },
    }),
    makeRecord({
      id: 'rec-tc1',
      seq: 2,
      kind: 'tool.call',
      payload: {
        call_id: 'call-1',
        tool_name: 'Read',
        tool_family: 'read',
        args: { file_path: 'alembic.ini' },
      },
    }),
    makeRecord({
      id: 'rec-tr1',
      seq: 3,
      kind: 'tool.result',
      payload: {
        call_id: 'call-1',
        tool_name: 'Read',
        status: 'ok',
        duration_ms: 42,
        body: 'ok',
      },
    }),
    makeRecord({
      id: 'rec-tc-abort',
      seq: 4,
      kind: 'tool.call',
      payload: {
        call_id: 'call-abort-2',
        tool_name: 'Bash',
        tool_family: 'bash',
        args: { command: 'pytest -q' },
      },
    }),
  ];

  it('在全部镜头下自动展开中断工具框并标红「异常中断 · 未返回结果」', () => {
    render(
      <RecordStream
        sessionId="sess-top5-demo"
        records={abortRecords}
        loading={false}
        loadingOlder={false}
        hasOlder={false}
        error={null}
        onLoadOlder={NOOP}
        abortedToolCallId="rec-tc-abort"
      />
    );

    // 切到「全部」镜头查看工具流
    fireEvent.click(screen.getByTestId('lens-all'));

    const rail = screen.getByTestId('turn-tools-rail');
    expect(rail.getAttribute('data-has-aborted')).toBe('true');
    expect(screen.getByTestId('tool-run-abort-pill').textContent).toContain('1 中断');
    // 已自动展开，无需点击 toggle 即可见到工具列表与异常中断徽标
    expect(screen.getByTestId('tool-run')).toBeTruthy();
    const abortedBadge = screen.getByTestId('tool-aborted-badge');
    expect(abortedBadge.textContent).toContain('异常中断 · 未返回结果');
    const abortedLines = screen
      .getAllByTestId('tool-run-line')
      .filter((el) => el.getAttribute('data-tool-aborted') === 'true');
    expect(abortedLines).toHaveLength(1);
    expect(abortedLines[0].classList.contains('tool-aborted')).toBe(true);
  });

  it('默认处于「对话」镜头时，收到中断点 scrollTarget 自动切到「全部」镜头并滚动高亮', () => {
    const scrollIntoViewMock = vi.fn();
    Element.prototype.scrollIntoView = scrollIntoViewMock;

    const { rerender } = render(
      <RecordStream
        sessionId="sess-top5-demo"
        records={abortRecords}
        loading={false}
        loadingOlder={false}
        hasOlder={false}
        error={null}
        onLoadOlder={NOOP}
        abortedToolCallId="rec-tc-abort"
        scrollTarget={null}
      />
    );

    // 初始为对话镜头，工具行不在 DOM 中
    expect(screen.queryByTestId('tool-aborted-badge')).toBeNull();

    // 触发「定位中断点」
    rerender(
      <RecordStream
        sessionId="sess-top5-demo"
        records={abortRecords}
        loading={false}
        loadingOlder={false}
        hasOlder={false}
        error={null}
        onLoadOlder={NOOP}
        abortedToolCallId="rec-tc-abort"
        abortLocateSeq={1}
        scrollTarget={{ recordId: 'rec-tc-abort', at: 1001 }}
      />
    );

    // 自动切至 all 镜头、展开工具框并滚动到中断行
    expect(screen.getByTestId('tool-aborted-badge').textContent).toContain('异常中断 · 未返回结果');
    expect(scrollIntoViewMock).toHaveBeenCalled();
  });

  it('默认对话镜头下不渲染任何顶部报错横幅或末尾提示条', () => {
    const { container } = render(
      <RecordStream
        sessionId="sess-top5-demo"
        records={abortRecords}
        loading={false}
        loadingOlder={false}
        hasOlder={false}
        error={null}
        onLoadOlder={NOOP}
        abortedToolCallId="rec-tc-abort"
      />
    );
    expect(screen.queryByTestId('top5-abort-alert')).toBeNull();
    expect(screen.queryByTestId('session-tail-notice')).toBeNull();
    expect(container.querySelector('.abort-alert-bar')).toBeNull();
  });
});
