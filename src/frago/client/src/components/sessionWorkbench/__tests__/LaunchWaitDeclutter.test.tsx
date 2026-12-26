/**
 * PM-RELEASE-20261225-LAUNCH-WAIT-DECLUTTER-1 专项回归单测：
 *
 * 逐项验证放行单 5 条业务终态验收标准：
 * 1. 彻底清除启动空窗期四处冗余等待噪音（无三步进度链、无跳秒计时器、无等待横栏、无禁用 Waiting 按钮与矛盾占位字）；
 * 2. 启动空窗期与常规运转态一致（顶栏克制运转中/Running、唯一小人踱步、空框显示停止/Stop、键入切换排队发送/Queue Send）；
 * 3. 空窗期继续追问 0ms 落入「待发队列 / Queue Next」实态条（零转圈、零「入队中…」、零虚化，支持编辑回填、撤销、多条调序，
 *    正式编号就绪后 FIFO 自动无损衔接至真实队列）；
 * 4. 真实启动失败原位克制兜底（原话与已排队追问完好保留、小人停步静坐、顶栏切为启动失败/Start failed、
 *    提供原位重试 / 编辑重发无损回填 / 放弃三阶动作）；
 * 5. 在途乐观队列项可即时撤销并进入本体 superseded_or_aborted 终态（严守零第二真源）。
 */

import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import i18n from '@/i18n';
import Composer from '../Composer';
import LaunchStreamEntry from '../LaunchStreamEntry';
import { removeSessionQueueItemCommand } from '@/commands/sessionCommands';
import { getIntentLifecycleState } from '@/ontology/runtime';
import { useSessionLedgerStore } from '@/stores/sessionLedgerStore';
import type { SessionLaunch } from '@/hooks/useSessionLaunch';

beforeAll(async () => {
  await i18n.changeLanguage('zh');
});

beforeEach(() => {
  useSessionLedgerStore.getState().reset();
});

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe('PM-RELEASE-20261225-LAUNCH-WAIT-DECLUTTER-1 · 启动空窗期去心智负担全链路验证', () => {
  it('启动空窗期静默稳态（中英双语）：零三步进度链、零跳秒、零等待横栏、空框显示停止、输入切排队发送', async () => {
    const launch: SessionLaunch = {
      handle: 'lw-calm-1',
      agent: 'agy',
      agentName: 'Antigravity CLI',
      cwd: '/Users/frago/repos/frago',
      text: '检查 仓库的pr请求，依次解释解决了什么问题。',
      sessionId: null,
      phase: 'claiming',
      error: null,
      at: Date.now(),
    };

    render(
      <>
        <LaunchStreamEntry launch={launch} />
        <Composer sessionId={null} family={null} launchPending running onSent={() => {}} />
      </>
    );

    // 气泡直接落位，零过程链与跳秒计时器
    expect(screen.getByTestId('launch-first-message').textContent).toBe(
      '检查 仓库的pr请求，依次解释解决了什么问题。'
    );
    expect(screen.queryByTestId('unified-launch-progress')).toBeNull();
    expect(screen.queryByTestId('launch-elapsed')).toBeNull();
    expect(screen.queryByTestId('composer-launch-wait-hint')).toBeNull();
    expect(screen.queryByTestId('composer-blocked')).toBeNull();

    // 小人踱步 + 空框常规「停止」按钮 + 忙碌态占位字
    expect(screen.getByTestId('composer-walker').getAttribute('data-walking')).toBe('yes');
    expect(screen.getByTestId('composer-stop-btn').textContent).toContain('停止');
    const input = screen.getByTestId('composer-input') as HTMLTextAreaElement;
    expect(input.placeholder).toBe('发下一条消息，敲 / 挑技能');

    // 切英文对照核验
    await act(async () => {
      await i18n.changeLanguage('en');
    });
    expect(input.placeholder).toBe('Send next message, or / for skills');
    expect(screen.getByTestId('composer-stop-btn').textContent).toContain('Stop');
    expect(screen.queryByText(/Waiting/i)).toBeNull();
    expect(screen.queryByText(/Preparing session/i)).toBeNull();

    // 键入追问立刻切为可提交按钮
    fireEvent.change(input, { target: { value: 'Also rank them by risk.' } });
    expect(screen.queryByTestId('composer-stop-btn')).toBeNull();
    const sendBtn = screen.getByTestId('composer-send') as HTMLButtonElement;
    expect(sendBtn.disabled).toBe(false);
    expect(sendBtn.textContent).toContain('Queue');

    await act(async () => {
      await i18n.changeLanguage('zh');
    });
  });

  it('空窗期多条追问 0ms 接住进待发队列，支持编辑回填、撤销、调序，并在正式编号就绪后按 FIFO 无损衔接至真实队列', async () => {
    const onEnqueue = vi.fn(async () => ({}));
    const { rerender } = render(
      <Composer
        sessionId={null}
        family={null}
        launchPending
        running
        onSent={() => {}}
        onEnqueue={onEnqueue}
      />
    );

    const input = screen.getByTestId('composer-input') as HTMLTextAreaElement;

    // 连续追问两句，0ms 清空输入框并实态落入待发队列
    fireEvent.change(input, { target: { value: '第一条追问：按风险排序' } });
    fireEvent.click(screen.getByTestId('composer-send'));
    expect(input.value).toBe('');

    fireEvent.change(input, { target: { value: '第二条追问：顺便检查单测' } });
    fireEvent.click(screen.getByTestId('composer-send'));
    expect(input.value).toBe('');

    expect(screen.getByTestId('session-queue-count').textContent).toBe('2');
    expect(screen.queryByTestId('session-queue-optimistic-status')).toBeNull();
    let rows = screen.getAllByTestId('session-queue-item');
    expect(rows).toHaveLength(2);
    expect(rows[0].textContent).toContain('第一条追问：按风险排序');
    expect(rows[1].textContent).toContain('第二条追问：顺便检查单测');
    expect(rows[0].className).not.toContain('opacity-75');

    // 上移第二条追问
    fireEvent.click(screen.getByTestId('session-queue-up-1'));
    rows = screen.getAllByTestId('session-queue-item');
    expect(rows[0].textContent).toContain('第二条追问：顺便检查单测');
    expect(rows[1].textContent).toContain('第一条追问：按风险排序');

    // 点击第一条的「编辑」无损回填输入框并移出队列，修改后重新入队
    fireEvent.click(screen.getAllByTestId('session-queue-edit')[0]);
    expect(input.value).toBe('第二条追问：顺便检查单测');
    expect(screen.getAllByTestId('session-queue-item')).toHaveLength(1);

    fireEvent.change(input, { target: { value: '第二条追问（补充构建结果）' } });
    fireEvent.click(screen.getByTestId('composer-send'));
    expect(screen.getAllByTestId('session-queue-item')).toHaveLength(2);

    // 编号就绪退出 launchPending：自动按当前顺序 FIFO 无损移交至真实队列
    rerender(
      <Composer
        sessionId="sid-ready-fifo"
        family="agy"
        launchPending={false}
        running
        onSent={() => {}}
        onEnqueue={onEnqueue}
      />
    );

    await waitFor(() => expect(onEnqueue).toHaveBeenCalledTimes(2));
    expect(onEnqueue).toHaveBeenNthCalledWith(1, '第一条追问：按风险排序', [], [], []);
    expect(onEnqueue).toHaveBeenNthCalledWith(2, '第二条追问（补充构建结果）', [], [], []);
  });

  it('真实启动失败兜底态：原话与追问保全、小人停步静坐、原位重试 / 编辑重发回填 / 放弃三键齐全', async () => {
    const onRetry = vi.fn();
    const onDismiss = vi.fn();
    const onResend = vi.fn(
      async (_draft: { text: string; images: unknown[]; documents: unknown[]; skills: string[] }) => {}
    );
    const failedLaunch: SessionLaunch = {
      handle: 'lw-fail-1',
      agent: 'agy',
      agentName: 'Antigravity CLI',
      cwd: '/Users/frago/repos/frago',
      text: '检查 仓库的pr请求，依次解释解决了什么问题。',
      sessionId: null,
      phase: 'failed',
      error: '代理进程意外退出',
      queuedFollowUps: [
        {
          id: 'fu-kept-1',
          text: '顺便按风险排序',
          images: [],
          documents: [],
          skills: [],
          employees: [],
          createdAt: Date.now(),
        },
      ],
      at: Date.now(),
    };

    const { rerender } = render(
      <>
        <LaunchStreamEntry
          launch={failedLaunch}
          onRetry={onRetry}
          onBackToEdit={() => {}}
          onDismiss={onDismiss}
        />
        <Composer
          sessionId={null}
          family={null}
          launchFailed
          running={false}
          launchFollowUps={failedLaunch.queuedFollowUps}
          failedLaunchPrefill={null}
          onResendFromFailedLaunch={onResend}
          onSent={() => {}}
        />
      </>
    );

    // 首句气泡退回中性描边、完整保留原话；失败条提示保住 1 条追问
    expect(screen.getByTestId('trail-bubble').getAttribute('data-fresh')).toBe('false');
    expect(screen.getByTestId('launch-first-message').textContent).toBe(
      '检查 仓库的pr请求，依次解释解决了什么问题。'
    );
    expect(screen.getByTestId('launch-failed-followups-kept').textContent).toContain('1');
    // 小人停步静坐，且不叠出待发队列条
    expect(screen.getByTestId('composer-walker').getAttribute('data-walking')).toBe('no');
    expect(screen.queryByTestId('session-message-queue')).toBeNull();

    // 三项兜底按钮齐全
    fireEvent.click(screen.getByTestId('launch-retry'));
    expect(onRetry).toHaveBeenCalledTimes(1);
    fireEvent.click(screen.getByTestId('launch-dismiss'));
    expect(onDismiss).toHaveBeenCalledTimes(1);

    // 模拟点击「编辑重发」回填原话至输入框并提交重发
    rerender(
      <>
        <LaunchStreamEntry
          launch={failedLaunch}
          onRetry={onRetry}
          onBackToEdit={() => {}}
          onDismiss={onDismiss}
        />
        <Composer
          sessionId={null}
          family={null}
          launchFailed
          running={false}
          launchFollowUps={failedLaunch.queuedFollowUps}
          failedLaunchPrefill={{ text: failedLaunch.text, at: 1 }}
          onResendFromFailedLaunch={onResend}
          onSent={() => {}}
        />
      </>
    );
    const input = screen.getByTestId('composer-input') as HTMLTextAreaElement;
    expect(input.value).toBe('检查 仓库的pr请求，依次解释解决了什么问题。');
    const sendBtn = screen.getByTestId('composer-send') as HTMLButtonElement;
    expect(sendBtn.disabled).toBe(false);
    fireEvent.click(sendBtn);
    await waitFor(() => expect(onResend).toHaveBeenCalledTimes(1));
    expect(onResend.mock.calls[0][0].text).toBe('检查 仓库的pr请求，依次解释解决了什么问题。');
  });

  it('在途乐观 queue_add 意图点击撤销时 0ms 转入本体 superseded_or_aborted 终态（零第二真源）', async () => {
    const store = useSessionLedgerStore.getState();
    store.addOptimisticIntent({
      clientIntentId: 'optimistic-999',
      sessionId: 'sid-opt-1',
      kind: 'queue_add',
      text: '尚未回包的追问',
      lifecycleState: 'in_flight',
      source: 'composer',
      createdAt: Date.now(),
      updatedAt: Date.now(),
    });

    const ok = await removeSessionQueueItemCommand('sid-opt-1', 'optimistic-999');
    expect(ok).toBe(true);
    const intent = useSessionLedgerStore
      .getState()
      .sessionsById['sid-opt-1']?.optimistic.find((it) => it.clientIntentId === 'optimistic-999');
    expect(intent).toBeTruthy();
    expect(getIntentLifecycleState(intent!)).toBe('superseded_or_aborted');
  });
});
