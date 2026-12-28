/**
 * Remote Assist（「远程协助」）首屏双角色分流与加入流测试：
 * - 首屏直接呈现「请人帮我操作（被协助方）」vs「帮对方操作（协助方）」双卡，不含「好友」导流条；
 * - 协助码输入框误贴 `fgw1_` 编码即时客观纠错拦截并禁用连接，不渲染跳「好友」按钮；
 * - 10 位协助码校验与 `bad_code` / `relay_down` / `busy` 三类受控报错处理。
 */

import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import i18n from '@/i18n';
import { usePageStore } from '@/stores/pageStore';
import { TeamError } from '@/hooks/useTeam';

const joinTeam = vi.fn();

vi.mock('@/hooks/useTeam', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/hooks/useTeam')>();
  return {
    ...actual,
    joinTeam: (...args: unknown[]) => joinTeam(...args),
    usePeerRecords: () => ({
      records: [],
      status: null,
      loading: false,
      error: null,
      trouble: null,
      expiredOrInvalid: false,
      reload: () => {},
    }),
  };
});

vi.mock('@/components/vibeTeaming/StartTeamPanel', () => ({
  default: ({
    commit,
    confirmLabel,
    lastStepLabel,
    onCancel,
  }: {
    commit: (sessionId: string) => Promise<unknown>;
    confirmLabel?: string;
    lastStepLabel?: string;
    onCancel: () => void;
  }) => (
    <div>
      <span data-testid="last-step">{lastStepLabel}</span>
      <button onClick={() => void commit('sid-1').catch(() => {})}>{confirmLabel}</button>
      <button onClick={onCancel}>回到填码</button>
    </div>
  ),
}));

import VibeTeamingPage from '../VibeTeamingPage';

beforeAll(async () => {
  await i18n.changeLanguage('zh');
});

beforeEach(() => {
  usePageStore.setState({
    currentPage: 'vibe_teaming',
    currentAssistCode: null,
  });
});

afterEach(() => {
  joinTeam.mockReset();
  vi.unstubAllGlobals();
});

function servingAssists(codes: string[]) {
  vi.stubGlobal(
    'fetch',
    vi.fn(async (input: RequestInfo | URL) => {
      const path = String(input);
      if ((path.includes('/api/assist') || path.includes('/api/pair')) && !path.includes('/join')) {
        return {
          ok: true,
          json: async () => ({
            member: 'm',
            configured: true,
            relay_url: 'https://www.frago.ai',
            prefix: '前缀 {code}：',
            interval_seconds: 15,
            assists: codes.map((code) => ({
              code,
              session_id: 'sid-old',
              side: 'A',
              assist_role: 'requester',
              active: true,
              pushed_seq: 0,
              relay_health: 'connected',
              consecutive_not_found: 0,
              next_sync_after: 0,
            })),
          }),
        } as Response;
      }
      if (path.includes('/workbench/sessions')) {
        return { ok: true, json: async () => [] } as unknown as Response;
      }
      if (path.includes('/records')) {
        return { ok: true, json: async () => ({ records: [], has_older: false }) } as Response;
      }
      return { ok: true, json: async () => ({}) } as Response;
    })
  );
}

describe('远程协助首屏分流与加入流', () => {
  it('首屏展示双角色分流卡且不含「好友」导流条，误贴 fgw1_ 仅客观拦截禁提交且不显示跳「好友」按钮', async () => {
    servingAssists([]);
    render(<VibeTeamingPage />);

    const input = await screen.findByTestId('ra-join-code-input');
    expect(screen.getByTestId('ra-requester-card')).toBeTruthy();
    expect(screen.getByTestId('ra-helper-card')).toBeTruthy();
    expect(screen.queryByTestId('ra-diff-strip')).toBeNull();
    expect(screen.queryByTestId('ra-goto-friends-btn')).toBeNull();

    fireEvent.change(input, { target: { value: 'fgw1_eyJ2IjoxLCJnIjoiYWJjIn0' } });
    const intercept = screen.getByTestId('ra-fgw1-intercept');
    expect(intercept.textContent).toContain('不是 10 位远程协助码');
    expect(intercept.textContent).not.toContain('好友');
    expect(screen.queryByTestId('ra-fgw1-goto-friends')).toBeNull();
    expect((screen.getByTestId('ra-join-next-btn') as HTMLButtonElement).disabled).toBe(true);
    expect(usePageStore.getState().currentPage).toBe('vibe_teaming');
  });

  it('码没填满 10 位时禁用连接钮并提示位数，填满 10 位可进入挑会话面板', async () => {
    servingAssists([]);
    render(<VibeTeamingPage />);

    const input = await screen.findByTestId('ra-join-code-input');
    const nextBtn = screen.getByTestId('ra-join-next-btn') as HTMLButtonElement;

    fireEvent.change(input, { target: { value: 'W4K9' } });
    expect(nextBtn.disabled).toBe(true);
    expect(screen.getByText(/协助码是 10 位/)).toBeTruthy();

    fireEvent.change(input, { target: { value: 'W4K9R7T2P8' } });
    expect(nextBtn.disabled).toBe(false);
    fireEvent.click(nextBtn);

    expect((await screen.findByTestId('last-step')).textContent).toBe('连上这个协助码');
  });

  it('已在进行中的协助页通过顶栏展开加入：已加入的码当场拦截不发请求，误贴 fgw1_ 仅拦截不跳好友', async () => {
    servingAssists(['AAAAAAAAAA']);
    render(<VibeTeamingPage />);

    const joinTrigger = await screen.findByText('帮对方操作');
    fireEvent.click(joinTrigger.closest('button') ?? joinTrigger);
    const input = await screen.findByTestId('ra-bar-join-input');

    fireEvent.change(input, { target: { value: 'AAAAAAAAAA' } });
    expect(screen.getByText('你已经在这场远程协助中了')).toBeTruthy();
    expect(joinTeam).not.toHaveBeenCalled();

    fireEvent.change(input, { target: { value: 'fgw1_eyJ2IjoxLCJnIjoiYWJjIn0' } });
    const intercept = screen.getByTestId('ra-fgw1-intercept');
    expect(intercept.textContent).toContain('不是 10 位远程协助码');
    expect(intercept.textContent).not.toContain('好友');
    expect(screen.queryByTestId('ra-fgw1-goto-friends')).toBeNull();
    expect(screen.getByText('下一步').closest('button')?.disabled).toBe(true);
  });

  it('协助码失效（bad_code）时提示修改协助码而不给「再试一次」', async () => {
    servingAssists([]);
    joinTeam.mockRejectedValue(new TeamError('这个协助码在中继上不可用', 'bad_code'));
    render(<VibeTeamingPage />);

    const input = await screen.findByTestId('ra-join-code-input');
    fireEvent.change(input, { target: { value: 'BBBBBBBBBB' } });
    fireEvent.click(screen.getByTestId('ra-join-next-btn'));
    const pickPanel = await screen.findByTestId('ra-join-pick-panel');
    fireEvent.click(within(pickPanel).getByText('连上并开始协助'));

    expect(await screen.findByText('这个协助码已过期或无效')).toBeTruthy();
    expect(screen.getByText('修改协助码')).toBeTruthy();
    expect(screen.queryByText('再试一次')).toBeNull();
  });

  it('中继暂不可达（relay_down）时展示底层的排查原话并提供「再试一次」', async () => {
    servingAssists([]);
    joinTeam.mockRejectedValue(new TeamError('连不上中继 https://www.frago.ai：timed out', 'relay_down'));
    render(<VibeTeamingPage />);

    const input = await screen.findByTestId('ra-join-code-input');
    fireEvent.change(input, { target: { value: 'BBBBBBBBBB' } });
    fireEvent.click(screen.getByTestId('ra-join-next-btn'));
    const pickPanel = await screen.findByTestId('ra-join-pick-panel');
    fireEvent.click(within(pickPanel).getByText('连上并开始协助'));

    expect(await screen.findByText('暂时连不上中继')).toBeTruthy();
    expect(screen.getByText(/timed out/)).toBeTruthy();
    expect(screen.getByText('再试一次')).toBeTruthy();
  });

  it('中继限流（busy）时展示倒计时且倒数期间隐藏重试钮', async () => {
    servingAssists([]);
    joinTeam.mockRejectedValue(new TeamError('中继请求较多', 'busy'));
    render(<VibeTeamingPage />);

    const input = await screen.findByTestId('ra-join-code-input');
    fireEvent.change(input, { target: { value: 'BBBBBBBBBB' } });
    fireEvent.click(screen.getByTestId('ra-join-next-btn'));
    const pickPanel = await screen.findByTestId('ra-join-pick-panel');
    fireEvent.click(within(pickPanel).getByText('连上并开始协助'));

    await screen.findByText('中继请求较多，稍等一会儿');
    expect(screen.getByText(/10 秒后可以再试/)).toBeTruthy();
    expect(screen.queryByText('再试一次')).toBeNull();

    await waitFor(() => expect(screen.getByText(/9 秒后可以再试/)).toBeTruthy(), {
      timeout: 3000,
    });
  });
});
