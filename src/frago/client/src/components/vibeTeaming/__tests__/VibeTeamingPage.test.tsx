/**
 * Remote Assist（「远程协助」· `#/assist`）进行中双角色控制室与自愈机制单元测试。
 *
 * 覆盖 PM-RELEASE-20261228-SOCIAL-ASSIST-1（AC-06 / AC-09 / Bug-R8）：
 * - 双角色顶栏徽章（requester vs helper）、脱敏协助码与一键复制、链路健康胶囊与红框「立即断开协助」；
 * - 左栏 3 档大白话权限控制条（直接操作 / 改动前确认 / 仅查看）、只读复选框与永久红线；
 * - 右栏对方真实授权横条、3 枚快捷场景填词胶囊（仅预填不自动发送）与单一干净指令框；
 * - `expired_or_invalid` 红色自愈横幅 + 单一「结束并清理」按钮与 `transient_retrying` 琥珀重连提示。
 */

import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, fireEvent, render, screen, within } from '@testing-library/react';
import i18n from '@/i18n';
import type { WorkbenchRecord } from '@/hooks/useWorkbenchRecords';
import type { TeamBinding, TeamStatus } from '@/hooks/useTeam';

const CODE = '7R7PEMN4PT';
const verify = (mid: string) =>
  `（核实来源：frago team verify --team-code ${CODE} --message ${mid}）`;

function rec(
  id: string,
  kind: WorkbenchRecord['kind'],
  text: string,
  ts: number,
  sessionId = 'sess-1'
): WorkbenchRecord {
  return {
    id,
    session_id: sessionId,
    group_id: null,
    seq: ts,
    ts,
    kind,
    agent_path: [],
    payload: { text },
    raw_available: false,
  };
}

const mineRecords: WorkbenchRecord[] = [
  rec('m1', 'user.say', `我的码是 ${CODE}，别外传`, 1_000),
  rec('m2', 'agent.say', '好的', 2_000),
  rec(
    'm3',
    'user.say',
    `【frago team】前缀\n\n帮我看一下你那边 frago --version\n\n${verify('mid-incoming-1')}`,
    3_000
  ),
];

const peerRecords: WorkbenchRecord[] = [
  rec('p1', 'user.say', '先做我自己的事', 1_000),
  rec('p2', 'user.say', `【frago team】前缀\n\n跑一下测试\n\n${verify('mid-outgoing-1')}`, 2_000),
  rec('p3', 'agent.say', '测试全过了', 3_000),
];

let activeBinding: TeamBinding;
let peerStatus: TeamStatus;
let peerExpired = false;
const sendToPeer = vi.fn(async () => 'mid-new');
const leaveTeam = vi.fn(async () => 'done' as const);
const saveRequestRules = vi.fn(async (rules: { read: 'do' | 'ask'; change: 'do' | 'ask' | 'refuse' }) => rules);
const reloadState = vi.fn(async () => {});

vi.mock('@/hooks/useTeam', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/hooks/useTeam')>();
  return {
    ...actual,
    useTeamState: () => ({
      state: {
        member: 'me',
        configured: true,
        relay_url: 'https://www.frago.ai',
        prefix: '',
        interval_seconds: 15,
        request_rules: { read: 'do', change: 'do' },
        assists: [activeBinding],
        teams: [activeBinding],
      },
      error: null,
      loading: false,
      reload: reloadState,
    }),
    usePeerRecords: () => ({
      records: peerRecords,
      status: peerStatus,
      loading: false,
      error: null,
      trouble: peerExpired ? 'bad_code' : null,
      expiredOrInvalid: peerExpired,
      reload: async () => {},
    }),
    sendToPeer: (...args: unknown[]) => sendToPeer(...(args as [])),
    leaveTeam: (...args: unknown[]) => leaveTeam(...(args as [])),
    saveRequestRules: (rules: { read: 'do' | 'ask'; change: 'do' | 'ask' | 'refuse' }) =>
      saveRequestRules(rules),
    verifyRelayed: async () => true,
  };
});

vi.mock('@/hooks/useWorkbenchRecords', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/hooks/useWorkbenchRecords')>();
  return {
    ...actual,
    useWorkbenchRecords: () => ({
      records: mineRecords,
      recordsSessionId: 'sess-1',
      loading: false,
      loadingOlder: false,
      hasOlder: false,
      error: null,
      loadOlder: async () => {},
      reload: async () => {},
      awaitingAgent: false,
      markSent: () => undefined,
      clearSent: () => {},
      settleSent: () => {},
      deliveredAt: null,
      outbound: [],
    }),
  };
});

vi.mock('@/hooks/useWorkbenchSessions', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/hooks/useWorkbenchSessions')>();
  return {
    ...actual,
    useWorkbenchSessions: () => ({
      sessions: [{ session_id: 'sess-1', family: 'claude-code', title: 't', status: 'idle' }],
      reload: async () => {},
    }),
  };
});

vi.mock('@/components/sessionWorkbench/Composer', () => ({
  default: () => (
    <button className="bg-accent-primary" data-testid="composer-send">
      Send
    </button>
  ),
}));

import VibeTeamingPage from '../VibeTeamingPage';

beforeAll(async () => {
  await i18n.changeLanguage('zh');
});

beforeEach(() => {
  activeBinding = {
    code: CODE,
    session_id: 'sess-1',
    side: 'A',
    assist_role: 'requester',
    active: true,
    pushed_seq: 3,
    relay_health: 'connected',
    consecutive_not_found: 0,
    next_sync_after: 0,
    push_trouble: '',
    push_trouble_transient: false,
  };
  peerStatus = { exists: true, side: 'A', peer_present: true, inbox: 0, peer_inbox: 0 };
  peerExpired = false;
  window.localStorage.clear();
});

afterEach(() => {
  vi.clearAllMocks();
});

describe('远程协助双角色控制室与脱敏协助码', () => {
  it('顶栏明确展示角色徽章、脱敏协助码、链路健康胶囊与一键断开按钮', async () => {
    const writeText = vi.fn(async () => {});
    Object.assign(navigator, { clipboard: { writeText } });

    render(<VibeTeamingPage />);
    const badge = screen.getByTestId('ra-role-badge');
    expect(badge.textContent).toContain('正在接受远程协助');
    expect(badge.querySelector('.ra-role-extra')).toBeTruthy();
    expect(screen.getByTestId('ra-health-pill').textContent).toContain('已连通');
    expect(document.body.textContent).not.toContain(CODE);
    expect(screen.getByTestId('team-code').textContent).toBe('7R7P••••••');
    // DEF-03：窄屏冗余按钮具备 ra-mob-hide 类
    expect(screen.getByText('请人帮我操作').closest('button')?.className).toContain('ra-mob-hide');
    expect(screen.getByText('帮对方操作').closest('button')?.className).toContain('ra-mob-hide');

    await act(async () => {
      fireEvent.click(screen.getByTestId('team-code-copy'));
    });
    expect(writeText).toHaveBeenCalledWith(CODE);

    await act(async () => {
      fireEvent.click(screen.getByTestId('ra-disconnect-btn'));
    });
    expect(leaveTeam).toHaveBeenCalledWith(CODE);
  });

  it('协助方视角明确展示蓝色「正在远程协助对方」徽章与对方真实授权态横条，且严禁渲染被协助方权限条', () => {
    activeBinding = { ...activeBinding, side: 'B', assist_role: 'helper' };
    peerStatus = { ...peerStatus, peer_rules: { read: 'do', change: 'ask' } };

    render(<VibeTeamingPage />);
    expect(screen.getByTestId('ra-role-badge').textContent).toContain('正在远程协助对方');
    expect(screen.getByTestId('ra-peer-auth-bar').textContent).toContain('对方要求改动前先确认');
    expect(screen.getByTestId('peer-tiers-source').textContent).toContain('对方已同步');
    // DEF-04(b)：协助方左栏严禁渲染被协助方权限控制条 MyRulesBar
    expect(screen.queryByTestId('my-rules')).toBeNull();
  });

  it('左栏三档大白话权限控制条可切换，并保留不可变红线与只读复选框', async () => {
    render(<VibeTeamingPage />);
    expect(screen.getByTestId('rule-do').getAttribute('aria-pressed')).toBe('true');
    expect(screen.getByTestId('ra-rules-hardline').textContent).toContain('永远拒绝');

    await act(async () => {
      fireEvent.click(screen.getByTestId('rule-ask'));
    });
    expect(saveRequestRules).toHaveBeenCalledWith({ read: 'do', change: 'ask' });

    await act(async () => {
      fireEvent.click(screen.getByTestId('ra-read-ask-checkbox'));
    });
    expect(saveRequestRules).toHaveBeenCalledWith({ read: 'ask', change: 'do' });
  });

  it('右栏 3 枚快捷场景胶囊仅预填单一输入框不自动发送，手动点击发送才下发指令', async () => {
    activeBinding = { ...activeBinding, side: 'B', assist_role: 'helper' };
    render(<VibeTeamingPage />);

    const instruct = screen.getByTestId('teams-instruct');
    // 严格单一指令输入框，空态时不渲染与 placeholder 重复的空闲提示行（DEF-04(c)）
    expect(within(instruct).getAllByRole('textbox')).toHaveLength(1);
    expect(within(instruct).queryByTestId('peer-prediction')).toBeNull();
    const ta = screen.getByTestId('ra-instruct-input') as HTMLTextAreaElement;

    fireEvent.click(screen.getByTestId('ra-scene-prompt'));
    expect(ta.value).toContain('提示词');
    expect(within(instruct).getByTestId('peer-prediction')).toBeTruthy();
    expect(sendToPeer).not.toHaveBeenCalled();

    fireEvent.click(screen.getByTestId('ra-scene-employee'));
    expect(ta.value).toContain('数字员工');
    expect(sendToPeer).not.toHaveBeenCalled();

    fireEvent.click(screen.getByTestId('ra-scene-debug'));
    expect(ta.value).toContain('报错');
    expect(sendToPeer).not.toHaveBeenCalled();

    await act(async () => {
      fireEvent.click(screen.getByTestId('teams-instruct-send'));
    });
    expect(sendToPeer).toHaveBeenCalledWith(CODE, expect.stringContaining('报错'));
  });

  it('Bug-R8 自愈横幅：expired_or_invalid 显示红色横幅与单一「结束并清理」按钮并禁用发送', async () => {
    activeBinding = {
      ...activeBinding,
      relay_health: 'expired_or_invalid',
      consecutive_not_found: 3,
    };
    peerExpired = true;

    render(<VibeTeamingPage />);
    expect(screen.getByTestId('ra-expired-banner').textContent).toContain('已停止自动重连');
    expect(screen.getByTestId('ra-health-pill').textContent).toContain('协助码已过期或失效');
    expect((screen.getByTestId('teams-instruct-send') as HTMLButtonElement).disabled).toBe(true);

    await act(async () => {
      fireEvent.click(screen.getByTestId('ra-cleanup-expired-btn'));
    });
    expect(leaveTeam).toHaveBeenCalledWith(CODE);
  });

  it('transient_retrying 显示琥珀自动重连提示条而不显示失效红条', () => {
    activeBinding = {
      ...activeBinding,
      relay_health: 'transient_retrying',
    };

    render(<VibeTeamingPage />);
    expect(screen.getByTestId('ra-retrying-banner').textContent).toContain('自动重连');
    expect(screen.queryByTestId('ra-expired-banner')).toBeNull();
  });

  it('帮助说明默认收起，点 ? 展开、点 × 收起，且不含「好友」导流文案与控件', () => {
    render(<VibeTeamingPage />);
    expect(screen.queryByTestId('ra-diff-strip')).toBeNull();
    expect(screen.queryByTestId('ra-goto-friends-btn')).toBeNull();
    expect(screen.queryByTestId('teams-guide')).toBeNull();
    fireEvent.click(screen.getByTestId('teams-help'));
    const guide = screen.getByTestId('teams-guide');
    expect(guide).toBeTruthy();
    expect(guide.textContent).not.toContain('好友');
    fireEvent.click(screen.getByLabelText('收起'));
    expect(screen.queryByTestId('teams-guide')).toBeNull();
  });
});
