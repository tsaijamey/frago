/**
 * PM-RELEASE-20261225-LAUNCH-WAIT-DECLUTTER-1 页面级回归单测：
 * 覆盖 SessionWorkbenchPage 在新建会话 claiming / warming / failed 三个阶段的表现：
 * 1. claiming 期：顶栏与常规运转态对齐（忙碌态徽标 + 运行中），零工程步骤链、零等待横栏，底部输入框立即可用；
 * 2. warming 期：顶栏保持忙碌态与运行中，底部无等待占位条；
 * 3. failed 期：顶栏显示「启动失败」且无忙碌态徽标；底部输入框保留且小人停步静坐；
 *    记录流原位保留用户原话与附件并提供「原位重试 / 编辑重发 / 放弃」，点击「编辑重发」无损回填草稿与附件。
 */

import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import type { SessionLaunch } from '@/hooks/useSessionLaunch';
import type { WorkbenchSession } from '@/hooks/useWorkbenchSessions';
import { usePageStore } from '@/stores/pageStore';
import i18n from '@/i18n';

const state = vi.hoisted(() => ({
  launch: null as SessionLaunch | null,
  sessions: [] as WorkbenchSession[],
  dismiss: vi.fn(),
  begin: vi.fn(),
  retry: vi.fn(async (..._args: unknown[]) => null),
  enqueueFollowUp: vi.fn(),
  removeFollowUp: vi.fn(),
  moveFollowUp: vi.fn(),
  replaceFollowUps: vi.fn(),
  reload: vi.fn(async () => {}),
}));

vi.mock('@/hooks/useWorkbenchSessions', async (importOriginal) => {
  const real = await importOriginal<typeof import('@/hooks/useWorkbenchSessions')>();
  return {
    ...real,
    useWorkbenchSessions: () => ({
      sessions: state.sessions,
      visible: state.sessions,
      todaySessions: state.sessions,
      loading: false,
      error: null,
      filter: 'all',
      setFilter: () => {},
      counts: { all: state.sessions.length, 'for-you': 0 },
      reload: state.reload,
    }),
  };
});

vi.mock('@/hooks/useWorkbenchRecords', async (importOriginal) => ({
  ...(await importOriginal<Record<string, unknown>>()),
  useWorkbenchRecords: (sid: string | null) => ({
    records: [],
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
    markSent: () => 'out-1',
    clearSent: () => {},
    settleSent: () => {},
    trails: [],
  }),
}));

vi.mock('@/hooks/useSessionLaunch', async (importOriginal) => ({
  ...(await importOriginal<Record<string, unknown>>()),
  useSessionLaunch: () => ({
    launch: state.launch,
    launches: state.launch ? [state.launch] : [],
    begin: (...args: unknown[]) => state.begin(...args),
    dismiss: () => state.dismiss(),
    retry: (...args: unknown[]) => state.retry(...args),
    enqueueFollowUp: (...args: unknown[]) => state.enqueueFollowUp(...args),
    removeFollowUp: (...args: unknown[]) => state.removeFollowUp(...args),
    moveFollowUp: (...args: unknown[]) => state.moveFollowUp(...args),
    replaceFollowUps: (...args: unknown[]) => state.replaceFollowUps(...args),
  }),
}));

vi.mock('@/api', async (importOriginal) => ({
  ...(await importOriginal<Record<string, unknown>>()),
  getTmuxWaiting: async () => ({ sessions: [] }),
  getSessionMarks: async () => ({ version: 1, marks: [] }),
  putSessionMarks: async (_sid: string, body: unknown) => body,
}));

import SessionWorkbenchPage from '../SessionWorkbenchPage';

const AGENTS_PAYLOAD = {
  default: 'agy',
  main_default: { agent_kernel: 'agy', blocked: false, block_reason: null },
  agents: [
    { agent_type: 'agy', display_name: 'Antigravity CLI', selectable: true, id_origin: 'claimed' },
    { agent_type: 'claude', display_name: 'Claude Code', selectable: true, id_origin: 'caller' },
  ],
};

function makeLaunch(over: Partial<SessionLaunch> = {}): SessionLaunch {
  return {
    handle: 'webui-r4-test-1',
    agentName: 'Antigravity CLI',
    cwd: '/Users/frago/.frago',
    text: 'QA 新会话复现测试：仅回复 OK 即可',
    sessionId: null,
    employeeId: 'hr',
    employeeTitle: '雇员招募者',
    employeeColor: 'emerald',
    phase: 'claiming',
    error: null,
    draft: {
      text: 'QA 新会话复现测试：仅回复 OK 即可',
      images: [{ id: 'img-r4-1', name: 'shot.png', dataUrl: 'data:image/png;base64,AA==' }],
      documents: [{ id: 'doc-r4-1', name: 'brief.md', size: 128, dataUrl: 'data:text/markdown;base64,IyA=' }],
      cwd: '/Users/frago/.frago',
      agent: 'agy',
    },
    at: Date.now() - 2_000,
    ...over,
  };
}

beforeAll(async () => {
  await i18n.changeLanguage('zh');
});

beforeEach(() => {
  localStorage.clear();
  state.launch = null;
  state.sessions = [];
  state.dismiss.mockReset();
  state.begin.mockReset();
  state.retry.mockReset();
  state.enqueueFollowUp.mockReset();
  state.removeFollowUp.mockReset();
  state.moveFollowUp.mockReset();
  state.replaceFollowUps.mockReset();
  state.reload.mockClear();
  usePageStore.setState({ workbenchSessionId: null, pendingWorkbenchLaunch: null });
  vi.stubGlobal(
    'fetch',
    vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes('/api/workbench/agents')) {
        return { ok: true, json: async () => AGENTS_PAYLOAD } as Response;
      }
      if (url.includes('/api/employees')) {
        return { ok: true, json: async () => ({ employees: [] }) } as Response;
      }
      if (url.includes('/api/system/directories')) {
        return { ok: true, json: async () => ({ home: '/Users/frago', cwd: '/Users/frago/.frago' }) } as Response;
      }
      return { ok: true, json: async () => ({ viewed: {}, items: [], records: [] }) } as Response;
    })
  );
});

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe('SessionWorkbenchPage 新建会话过渡态（PM-RELEASE-20261225-LAUNCH-WAIT-DECLUTTER-1 回归验收）', () => {
  it('claiming 阶段呈现与常规运转态一致的静默稳态：顶栏克制显示运行中、无工程进度条、无等待横栏、输入框立即可用', () => {
    state.launch = makeLaunch({ phase: 'claiming', sessionId: null });

    render(<SessionWorkbenchPage />);

    // 顶栏与常规运转态一致，不暴露「准备会话中」工程词
    expect(screen.getByTestId('head-dual-state').getAttribute('data-state')).toBe('busy');
    const headStatus = screen.getByTestId('head-launch-status');
    expect(headStatus.getAttribute('data-phase')).toBe('claiming');
    expect(headStatus.textContent).toContain('运行中');
    expect(headStatus.textContent).not.toContain('准备会话中');

    // 主区仅保留标准首句气泡，零三步进度链与跳秒计时器
    expect(screen.getByTestId('launch-first-message').textContent).toBe(
      'QA 新会话复现测试：仅回复 OK 即可'
    );
    expect(screen.queryByTestId('unified-launch-progress')).toBeNull();
    expect(screen.queryByTestId('launch-elapsed')).toBeNull();

    // 底部真实胶囊框：无误导条、无等待横栏、空框显示停止、常规忙碌占位字、小人踱步
    expect(screen.queryByTestId('composer-blocked')).toBeNull();
    expect(screen.queryByTestId('composer-launch-wait-hint')).toBeNull();
    expect(screen.getByTestId('composer-walker').getAttribute('data-walking')).toBe('yes');
    expect(screen.getByTestId('composer-stop-btn').textContent).toContain('停止');
    const input = screen.getByTestId('composer-input') as HTMLTextAreaElement;
    expect(input.disabled).toBe(false);
    expect(input.placeholder).toBe('发下一条消息，敲 / 挑技能');
  });

  it('warming 阶段（已认领真实编号）保持顶栏忙碌态与运行中，底部无等待占位条', () => {
    state.launch = makeLaunch({ phase: 'warming', sessionId: 'sid-warm-1' });
    usePageStore.setState({ workbenchSessionId: 'sid-warm-1' });

    render(<SessionWorkbenchPage />);

    const dualState = screen.getByTestId('head-dual-state');
    expect(dualState.getAttribute('data-state')).toBe('busy');
    const headStatus = screen.getByTestId('head-launch-status');
    expect(headStatus.getAttribute('data-phase')).toBe('warming');
    expect(headStatus.textContent).toContain('运行中');

    expect(screen.queryByTestId('composer-blocked')).toBeNull();
    expect(screen.queryByTestId('composer-launch-wait-hint')).toBeNull();
  });

  it('failed 阶段顶栏切为启动失败、小人停步静坐，原位保留原话与附件并提供原位重试 / 编辑重发 / 放弃', async () => {
    state.launch = makeLaunch({
      phase: 'failed',
      sessionId: null,
      error: '启动超时：40 秒内未能完成首句认领',
    });

    render(<SessionWorkbenchPage />);

    // 顶栏显示启动失败，无忙碌态徽标
    expect(screen.queryByTestId('head-dual-state')).toBeNull();
    const headStatus = screen.getByTestId('head-launch-status');
    expect(headStatus.getAttribute('data-phase')).toBe('failed');
    expect(headStatus.textContent).toContain('启动失败');

    // 底部输入框保留且小人停步静坐
    expect(screen.getByTestId('composer')).toBeTruthy();
    expect(screen.getByTestId('composer-walker').getAttribute('data-walking')).toBe('no');

    // 主区完整保留用户原话、图片/文档附件与后端失败原因
    expect(screen.getByTestId('launch-first-message').textContent).toBe(
      'QA 新会话复现测试：仅回复 OK 即可'
    );
    const atts = screen.getByTestId('launch-attachments');
    expect(atts.textContent).toContain('shot.png');
    expect(atts.textContent).toContain('brief.md');
    expect(screen.getByTestId('launch-error').textContent).toContain(
      '启动超时：40 秒内未能完成首句认领'
    );

    // 点击「原位重试」调用 retry
    fireEvent.click(screen.getByTestId('launch-retry'));
    expect(state.retry).toHaveBeenCalledWith('webui-r4-test-1');

    // 点击「编辑重发」无损回填原话与图片/文档附件到底部输入框
    fireEvent.click(screen.getByTestId('launch-back-to-edit'));
    await waitFor(() => {
      expect((screen.getByTestId('composer-input') as HTMLTextAreaElement).value).toBe(
        'QA 新会话复现测试：仅回复 OK 即可'
      );
    });
    expect(screen.getByAltText('shot.png')).toBeTruthy();
    expect(screen.getByTestId('composer-doc').textContent).toContain('brief.md');
  });

  it('failed 阶段点击「放弃」调用 dismiss 退出启动态', () => {
    state.launch = makeLaunch({
      phase: 'failed',
      sessionId: null,
      error: '冷启动进程退出',
    });

    render(<SessionWorkbenchPage />);
    fireEvent.click(screen.getByTestId('launch-dismiss'));
    expect(state.dismiss).toHaveBeenCalledTimes(1);
  });
});
