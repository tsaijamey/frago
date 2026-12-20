/**
 * PM-RELEASE-20261219-NEW-SESSION-RELIABILITY-1（前端 Track-FE · R4）页面级回归单测：
 * 覆盖 SessionWorkbenchPage 在新建会话 claiming / warming / failed 三个阶段的表现：
 * 1. claiming 期：顶栏压制「忙碌态 · 默认排队下一条」徽标，仅保留「准备会话中」；
 *    底部 Composer 不渲染 composer-blocked（「从左边挑一项任务」），且轻提示条与 placeholder 不叠字；
 * 2. warming 期：顶栏恢复「忙碌态 · 默认排队下一条」与「运行中」；底部 Composer 退出 launchPending；
 * 3. failed 期：顶栏显示「启动失败」且不显示忙碌态徽标；底部 Composer 隐藏；
 *    记录流原位保留用户原话与附件并提供「编辑重发 / 放弃」，点击「编辑重发」无损回填草稿与附件。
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
    begin: (...args: unknown[]) => state.begin(...args),
    dismiss: () => state.dismiss(),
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

describe('SessionWorkbenchPage 新建会话过渡态（R4 回归验收）', () => {
  it('claiming 阶段压制顶栏 head-dual-state 忙碌徽标，且底部无 composer-blocked 与文案叠字', () => {
    state.launch = makeLaunch({ phase: 'claiming', sessionId: null });

    render(<SessionWorkbenchPage />);

    // 顶栏仅保留克制的「准备会话中」，绝不并排亮出「忙碌态 · 默认排队下一条」
    expect(screen.queryByTestId('head-dual-state')).toBeNull();
    const headStatus = screen.getByTestId('head-launch-status');
    expect(headStatus.getAttribute('data-phase')).toBe('claiming');
    expect(headStatus.textContent).toContain('准备会话中');

    // 主区展示统一用户语言单行投递链
    expect(screen.getByTestId('unified-launch-progress').textContent).toContain('准备会话');

    // 底部真实胶囊框：绝无「从左边挑一项任务」误导条，轻提示条与 placeholder 不叠字
    expect(screen.queryByTestId('composer-blocked')).toBeNull();
    expect(screen.getByTestId('composer-launch-wait-hint').textContent).toContain(
      '会话就绪后可继续追问'
    );
    const input = screen.getByTestId('composer-input') as HTMLTextAreaElement;
    expect(input.disabled).toBe(false);
    expect(input.placeholder).toBe('可先在此打字草拟下一句…');
    expect(input.placeholder).not.toContain('会话就绪后可继续追问');
  });

  it('warming 阶段（已认领真实编号）恢复顶栏忙碌态徽标与运行中状态，并退出等待占位态', () => {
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

  it('failed 阶段展示启动失败且不渲染忙碌徽标或输入框，原位保留原话与附件并支持编辑重发与放弃', async () => {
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

    // 底部输入框在失败态隐藏
    expect(screen.queryByTestId('composer')).toBeNull();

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

    // 点击「编辑重发」触发 dismiss 并无损回填原话与图片/文档附件到新建表单
    fireEvent.click(screen.getByTestId('launch-back-to-edit'));
    expect(state.dismiss).toHaveBeenCalledTimes(1);
    await waitFor(() => {
      const box = document.getElementById('new-session-input-box') as HTMLTextAreaElement | null;
      expect(box?.value).toBe('QA 新会话复现测试：仅回复 OK 即可');
    });
    expect(screen.getByAltText('shot.png')).toBeTruthy();
    expect(screen.getByTestId('new-session-doc').textContent).toContain('brief.md');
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
