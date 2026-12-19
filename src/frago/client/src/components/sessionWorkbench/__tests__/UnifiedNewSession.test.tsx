/**
 * PM-RELEASE-20261207-UNIFIED-NEW-SESSION-1（方案 A 全链路统一）专项单元测试。
 *
 * 覆盖：
 * 1. NewSessionModal 锁定员工精简模式（跳过员工列表拉取、44px 身份条、隐藏模式卡、不改写全局记忆）；
 * 2. 全局 Tasks 新建任务单行紧凑参数条对齐（内核下拉 + 按需展开目录抽屉）；
 * 3. EmployeeAvatar 边界尺寸内联锁死防御（杜绝 SVG 溢出）；
 * 4. RecordStream 直接承接新建启动态（准备会话 › 发送中 › 已接手、失败保原话与附件、真实记录接管防双气泡）；
 * 5. Composer 启动空窗期真实输入框可打字草拟 + 轻提示 + 就绪后保留草稿；
 * 6. useSessionLaunch 实时订阅 WebSocket session_launch_resolved 事件；
 * 7. EmployeeFocusWorkspace 右栏原地内联新建 + 提交后原地承接与左栏顶部高亮条目。
 */

import { act, fireEvent, render, renderHook, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import i18n from '@/i18n';
import EmployeeAvatar from '@/components/employees/EmployeeAvatar';
import NewSessionModal from '../NewSessionModal';
import RecordStream from '../RecordStream';
import Composer from '../Composer';
import EmployeeFocusWorkspace from '@/components/employees/EmployeeFocusWorkspace';
import { useSessionLaunch, type SessionLaunch } from '@/hooks/useSessionLaunch';
import type { EmployeePost } from '@/hooks/useEmployees';
import type { PendingLaunch } from '@/hooks/useAgentClients';
import { getWebSocketClient, MessageType, type WebSocketMessage } from '@/api/websocket';

const STOCK_EMP: EmployeePost = {
  member_post_id: 'stock',
  title: 'Stock 专员',
  description: 'A 股与 ETF 投研分析',
  work_scope: '股票研究',
  agent_kernel: 'claude',
  cwd: '/Users/frago/.frago/data/stock',
  skills: ['stock-research'],
  color: 'emerald',
  active_session_ids: [],
} as unknown as EmployeePost;

const AGENTS_PAYLOAD = {
  default: 'claude',
  main_default: { agent_kernel: 'claude', blocked: false, block_reason: null },
  agents: [
    { agent_type: 'claude', display_name: 'Claude Code', selectable: true, id_origin: 'caller' },
    { agent_type: 'codex', display_name: 'codex', selectable: true, id_origin: 'claimed' },
    { agent_type: 'opencode', display_name: 'opencode', selectable: false, reason: 'not_installed' },
  ],
};

beforeAll(async () => {
  await i18n.changeLanguage('zh');
});

beforeEach(() => {
  localStorage.clear();
});

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe('1. EmployeeAvatar 容器尺寸内联锁死防御', () => {
  it('显式内联锁死外层与 img 宽高及上下限，覆盖 20 / 22 / 24 / 28px', () => {
    const { rerender } = render(<EmployeeAvatar employeeId="stock" size={20} testId="av-test" />);
    const checkSize = (px: number) => {
      const root = screen.getByTestId('av-test');
      expect(root.style.width).toBe(`${px}px`);
      expect(root.style.height).toBe(`${px}px`);
      expect(root.style.minWidth).toBe(`${px}px`);
      expect(root.style.maxWidth).toBe(`${px}px`);
      expect(root.style.minHeight).toBe(`${px}px`);
      expect(root.style.maxHeight).toBe(`${px}px`);
      const img = root.querySelector('img') as HTMLImageElement;
      expect(img.style.width).toBe(`${px}px`);
      expect(img.style.maxWidth).toBe('100%');
    };
    checkSize(20);
    rerender(<EmployeeAvatar employeeId="stock" size={22} testId="av-test" />);
    checkSize(22);
    rerender(<EmployeeAvatar employeeId="stock" size={24} testId="av-test" />);
    checkSize(24);
    rerender(<EmployeeAvatar employeeId="stock" size={28} testId="av-test" />);
    checkSize(28);
  });
});

describe('2. NewSessionModal 锁定员工精简模式 & 全局单行参数条对齐', () => {
  it('锁定员工模式跳过全量员工拉取、渲染 44px 身份条、隐藏模式卡、提交不改写全局记忆', async () => {
    localStorage.setItem('frago-workbench-last-employee', 'personal-assistant');
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.includes('/api/workbench/agents')) {
        return { ok: true, json: async () => AGENTS_PAYLOAD } as Response;
      }
      if (url.includes('/api/system/directories')) {
        return { ok: true, json: async () => ({ home: '/Users/frago', cwd: '/Users/frago' }) } as Response;
      }
      if (url.includes('/api/workbench/sessions') && init?.method === 'POST') {
        const launch: PendingLaunch = {
          handle: 'webui-test-1',
          agent: 'claude',
          display_name: 'Claude Code',
          cwd: '/Users/frago/.frago/data/stock',
          session_id: 'sid-stock-1',
          error: null,
          finished: false,
        };
        return { ok: true, json: async () => launch } as Response;
      }
      return { ok: true, json: async () => ({}) } as Response;
    });
    vi.stubGlobal('fetch', fetchMock);

    const onCreated = vi.fn();
    const onOpenDetail = vi.fn();
    const onClose = vi.fn();

    render(
      <NewSessionModal
        isOpen
        lockedEmployee={STOCK_EMP}
        onOpenEmployeeDetail={onOpenDetail}
        onClose={onClose}
        onCreated={onCreated}
      />
    );

    // 44px 身份条与 24px 头像就绪
    expect(screen.getByTestId('emp-focus-new-header')).toBeTruthy();
    expect(screen.getByTestId('emp-focus-new-avatar').style.width).toBe('24px');
    expect(screen.queryByTestId('new-session-employee-skeleton')).toBeNull();
    // 跳过全量员工拉取
    const empCalls = fetchMock.mock.calls.filter((c) => String(c[0]).includes('/api/employees'));
    expect(empCalls).toHaveLength(0);

    // 详情设置回调畅通
    fireEvent.click(screen.getByTestId('emp-focus-new-detail-btn'));
    expect(onOpenDetail).toHaveBeenCalledWith(STOCK_EMP);

    // 单行紧凑参数条同构
    await waitFor(() => {
      expect(screen.getByTestId('ns-kernel-trigger').textContent).toContain('Claude Code');
    });
    expect(screen.getByTestId('ns-cwd-toggle').textContent).toContain('~/.frago/data/stock');

    // 输入并提交，不改写全局 LAST_EMPLOYEE_KEY
    const textarea = document.getElementById('new-session-input-box') as HTMLTextAreaElement;
    fireEvent.change(textarea, { target: { value: '看看今天沪深300走势' } });
    fireEvent.click(screen.getByTestId('new-session-send'));

    await waitFor(() => expect(onCreated).toHaveBeenCalledTimes(1));
    expect(localStorage.getItem('frago-workbench-last-employee')).toBe('personal-assistant');
  });

  it('全局模式点击内核下拉可临时切换并一键恢复默认，点击目录胶囊按需展开抽屉', async () => {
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
          return { ok: true, json: async () => ({ home: '/Users/frago', cwd: '/Users/frago/Repos/frago' }) } as Response;
        }
        return { ok: true, json: async () => ({}) } as Response;
      })
    );

    render(<NewSessionModal isOpen onClose={() => {}} onCreated={() => {}} />);

    await waitFor(() => {
      expect(screen.getByTestId('ns-kernel-trigger').textContent).toContain('Claude Code');
    });

    // 点开内核下拉并切换 codex
    fireEvent.click(screen.getByTestId('ns-kernel-trigger'));
    expect(screen.getByTestId('ns-kernel-menu')).toBeTruthy();
    fireEvent.click(screen.getByTestId('agent-codex'));
    expect(screen.getByTestId('new-session-temp-switch-badge')).toBeTruthy();
    expect(screen.getByTestId('new-session-revert-default')).toBeTruthy();

    // 恢复默认
    fireEvent.click(screen.getByTestId('new-session-revert-default'));
    expect(screen.queryByTestId('new-session-temp-switch-badge')).toBeNull();

    // 目录抽屉默认收起，点击胶囊按需展开
    expect(screen.queryByTestId('ns-cwd-drawer')).toBeNull();
    fireEvent.click(screen.getByTestId('ns-cwd-toggle'));
    expect(screen.getByTestId('ns-cwd-drawer')).toBeTruthy();
  });
});

describe('3. RecordStream 直接承接新建启动态 & 防止双气泡', () => {
  const baseLaunch: SessionLaunch = {
    handle: 'webui-stream-1',
    agentName: 'codex',
    cwd: '/Users/frago/Repos/frago',
    text: '帮我分析这份财报',
    sessionId: null,
    phase: 'claiming',
    error: null,
    draft: {
      text: '帮我分析这份财报',
      images: [{ id: 'img-1', name: 'chart.png', dataUrl: 'data:image/png;base64,AA==' }],
      documents: [],
    },
    at: Date.now(),
  };

  it('claiming / warming 态展示统一用户语言单行状态链，无底层工程术语；failed 态保留原话与附件', () => {
    const onEdit = vi.fn();
    const onDismiss = vi.fn();
    const { rerender } = render(
      <RecordStream
        sessionId={null}
        pendingLaunch={baseLaunch}
        records={[]}
        loading={false}
        loadingOlder={false}
        hasOlder={false}
        error={null}
        onLoadOlder={() => {}}
      />
    );

    const progress = screen.getByTestId('unified-launch-progress');
    expect(progress.textContent).toContain('准备会话');
    expect(progress.textContent).toContain('发送中');
    expect(progress.textContent).toContain('已接手');
    expect(progress.textContent).not.toContain('认领编号');
    expect(progress.textContent).not.toContain('写下第一笔');
    expect(screen.getByTestId('launch-attachments').textContent).toContain('chart.png');

    // warming 态：前两步打勾，第三步进行中
    rerender(
      <RecordStream
        sessionId="sid-real-1"
        pendingLaunch={{ ...baseLaunch, phase: 'warming', sessionId: 'sid-real-1' }}
        records={[]}
        loading={false}
        loadingOlder={false}
        hasOlder={false}
        error={null}
        onLoadOlder={() => {}}
      />
    );
    const steps = screen.getAllByTestId('launch-step');
    expect(steps[0].getAttribute('data-state')).toBe('done');
    expect(steps[1].getAttribute('data-state')).toBe('done');
    expect(steps[2].getAttribute('data-state')).toBe('active');

    // failed 态：保留原话与附件，提供编辑重发/放弃
    rerender(
      <RecordStream
        sessionId={null}
        pendingLaunch={{ ...baseLaunch, phase: 'failed', error: '进程退出' }}
        onEditRetryLaunch={onEdit}
        onDismissLaunch={onDismiss}
        records={[]}
        loading={false}
        loadingOlder={false}
        hasOlder={false}
        error={null}
        onLoadOlder={() => {}}
      />
    );
    expect(screen.getByTestId('launch-first-message').textContent).toBe('帮我分析这份财报');
    expect(screen.getByTestId('launch-attachments').textContent).toContain('chart.png');
    fireEvent.click(screen.getByTestId('launch-back-to-edit'));
    expect(onEdit).toHaveBeenCalledTimes(1);
    fireEvent.click(screen.getByTestId('launch-dismiss'));
    expect(onDismiss).toHaveBeenCalledTimes(1);

    // 真实记录拉回时占位气泡立即消失，绝不双气泡
    rerender(
      <RecordStream
        sessionId="sid-real-1"
        pendingLaunch={{ ...baseLaunch, phase: 'warming', sessionId: 'sid-real-1' }}
        records={[
          {
            id: 'rec-1',
            seq: 1,
            ts: new Date().toISOString(),
            kind: 'user.say',
            source: 'codex',
            group_id: null,
            agent_path: [],
            payload: { text: '帮我分析这份财报', attachments: [] },
          } as never,
        ]}
        loading={false}
        loadingOlder={false}
        hasOlder={false}
        error={null}
        onLoadOlder={() => {}}
      />
    );
    expect(screen.queryByTestId('unified-launch-entry')).toBeNull();
  });
});

describe('4. Composer 新建空窗期允许打字草拟并在就绪后保留草稿', () => {
  it('launchPending=true 时不渲染 composer-blocked、无叠字、不禁用输入框，编号就绪后草稿完整保留', async () => {
    const { rerender } = render(
      <Composer sessionId={null} family={null} launchPending running onSent={() => {}} />
    );

    // R4 核心断言：launchPending=true 时绝不渲染「从左边挑一项任务」误导条
    expect(screen.queryByTestId('composer-blocked')).toBeNull();

    const waitHint = screen.getByTestId('composer-launch-wait-hint');
    expect(waitHint.textContent).toContain('会话就绪后可继续追问');

    const textarea = screen.getByTestId('composer-input') as HTMLTextAreaElement;
    expect(textarea.disabled).toBe(false);
    // 输入框 placeholder 与上方轻提示条文案不重复（消除叠字）
    expect(textarea.placeholder).toBe('可先在此打字草拟下一句…');
    expect(textarea.placeholder).not.toContain('会话就绪后可继续追问');

    fireEvent.change(textarea, { target: { value: '顺便对比一下去年同期' } });
    expect(textarea.value).toBe('顺便对比一下去年同期');

    // 英文语境下同样无 composer-blocked 且无叠字
    await act(async () => {
      await i18n.changeLanguage('en');
    });
    expect(screen.queryByTestId('composer-blocked')).toBeNull();
    expect(screen.getByTestId('composer-launch-wait-hint').textContent).toContain(
      'You can follow up once the session is ready'
    );
    expect((screen.getByTestId('composer-input') as HTMLTextAreaElement).placeholder).toBe(
      'Draft your next message here…'
    );
    await act(async () => {
      await i18n.changeLanguage('zh');
    });

    // 编号认领就绪后，草稿保留不丢失
    rerender(
      <Composer
        sessionId="sid-real-2"
        family="codex"
        launchPending={false}
        running
        onSent={() => {}}
      />
    );
    expect(screen.queryByTestId('composer-launch-wait-hint')).toBeNull();
    expect(screen.queryByTestId('composer-blocked')).toBeNull();
    expect((screen.getByTestId('composer-input') as HTMLTextAreaElement).value).toBe(
      '顺便对比一下去年同期'
    );

    // 对比：非新建等待态且无选中会话时，仍正常渲染 composer-blocked
    rerender(
      <Composer sessionId={null} family={null} launchPending={false} running={false} onSent={() => {}} />
    );
    expect(screen.getByTestId('composer-blocked').textContent).toContain('从左边挑一项任务');
  });
});

describe('5. useSessionLaunch 订阅后端 WS session_launch_resolved 实时事件', () => {
  it('收到认领成功推送后毫秒级切换 warming 并回调 onReady', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => ({
        ok: true,
        json: async () => ({
          handle: 'webui-ws-1',
          agent: 'codex',
          display_name: 'codex',
          cwd: '/tmp',
          session_id: null,
          error: null,
          finished: false,
        }),
      }) as Response)
    );

    const handlers = new Set<(msg: WebSocketMessage) => void>();
    const ws = getWebSocketClient();
    vi.spyOn(ws, 'on').mockImplementation((type, cb) => {
      if (type === MessageType.SESSION_LAUNCH_RESOLVED) handlers.add(cb);
      return () => {
        handlers.delete(cb);
      };
    });

    const onReady = vi.fn();
    const reload = vi.fn();
    const { result } = renderHook(() => useSessionLaunch({ sessions: [], reload, onReady }));

    act(() => {
      result.current.begin(
        {
          handle: 'webui-ws-1',
          agent: 'codex',
          display_name: 'codex',
          cwd: '/tmp',
          session_id: null,
          error: null,
          finished: false,
        },
        '测试实时推送'
      );
    });
    expect(result.current.launch?.phase).toBe('claiming');

    act(() => {
      for (const h of handlers) {
        h({
          type: MessageType.SESSION_LAUNCH_RESOLVED,
          timestamp: new Date().toISOString(),
          data: { handle: 'webui-ws-1', session_id: 'sid-ws-resolved', error: null },
        });
      }
    });

    await waitFor(() => expect(result.current.launch?.phase).toBe('warming'));
    expect(result.current.launch?.sessionId).toBe('sid-ws-resolved');
    expect(onReady).toHaveBeenCalledWith('sid-ws-resolved');
    expect(reload).toHaveBeenCalled();
  });

  it('收到后端 40s 有界认领超时或启动失败推送后立即转入 failed 并保留原话与附件（无需干等 90s）', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => ({
        ok: true,
        json: async () => ({
          handle: 'webui-ws-fail',
          agent: 'agy',
          display_name: 'Antigravity CLI',
          cwd: '/tmp',
          session_id: null,
          error: '启动超时：40 秒内未能完成首句认领',
          finished: true,
        }),
      }) as Response)
    );

    const handlers = new Set<(msg: WebSocketMessage) => void>();
    const ws = getWebSocketClient();
    vi.spyOn(ws, 'on').mockImplementation((type, cb) => {
      if (type === MessageType.SESSION_LAUNCH_RESOLVED) handlers.add(cb);
      return () => {
        handlers.delete(cb);
      };
    });

    const onReady = vi.fn();
    const reload = vi.fn();
    const { result } = renderHook(() => useSessionLaunch({ sessions: [], reload, onReady }));

    const draft = {
      text: '帮我核查这份附件',
      images: [{ id: 'img-fail-1', name: 'snap.png', dataUrl: 'data:image/png;base64,AA==' }],
      documents: [{ id: 'doc-fail-1', name: 'spec.md', size: 128, dataUrl: 'data:text/markdown;base64,IyA=' }],
      cwd: '/tmp',
      agent: 'agy',
    };

    act(() => {
      result.current.begin(
        {
          handle: 'webui-ws-fail',
          agent: 'agy',
          display_name: 'Antigravity CLI',
          cwd: '/tmp',
          session_id: null,
          error: null,
          finished: false,
        },
        draft.text,
        draft
      );
    });
    expect(result.current.launch?.phase).toBe('claiming');

    act(() => {
      for (const h of handlers) {
        h({
          type: MessageType.SESSION_LAUNCH_RESOLVED,
          timestamp: new Date().toISOString(),
          data: {
            handle: 'webui-ws-fail',
            session_id: null,
            error: '启动超时：40 秒内未能完成首句认领',
            finished: true,
          },
        });
      }
    });

    await waitFor(() => expect(result.current.launch?.phase).toBe('failed'));
    expect(result.current.launch?.error).toBe('启动超时：40 秒内未能完成首句认领');
    expect(result.current.launch?.text).toBe('帮我核查这份附件');
    expect(result.current.launch?.draft?.images).toHaveLength(1);
    expect(result.current.launch?.draft?.documents).toHaveLength(1);
    expect(onReady).not.toHaveBeenCalled();
  });
});

describe('6. EmployeeFocusWorkspace 右栏原地内联新建与提交归属闭环', () => {
  it('点击新建会话原地打开精简舞台（零弹窗），提交后原地留在本页且左栏顶部即刻高亮新条目', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        if (url.includes('/api/workbench/agents')) {
          return { ok: true, json: async () => AGENTS_PAYLOAD } as Response;
        }
        if (url.includes('/api/system/directories')) {
          return { ok: true, json: async () => ({ home: '/Users/frago', cwd: '/Users/frago' }) } as Response;
        }
        if (url.includes('/api/workbench/sessions') && init?.method === 'POST') {
          return {
            ok: true,
            json: async () => ({
              handle: 'webui-emp-1',
              agent: 'codex',
              display_name: 'codex',
              cwd: '/Users/frago/.frago/data/stock',
              session_id: null,
              error: null,
              finished: false,
            }),
          } as Response;
        }
        if (url.includes('/api/workbench/sessions/pending/')) {
          return {
            ok: true,
            json: async () => ({
              handle: 'webui-emp-1',
              agent: 'codex',
              display_name: 'codex',
              cwd: '/Users/frago/.frago/data/stock',
              session_id: null,
              error: null,
              finished: false,
            }),
          } as Response;
        }
        if (url.includes('/api/employees/stock/sessions')) {
          return { ok: true, json: async () => ({ sessions: [] }) } as Response;
        }
        return { ok: true, json: async () => ({ items: [], records: [] }) } as Response;
      })
    );

    const onSessionCreated = vi.fn();
    render(
      <EmployeeFocusWorkspace
        employee={STOCK_EMP}
        workbenchSessions={[]}
        pendingQueueIndex={-1}
        onBackToGrid={() => {}}
        onOpenDetail={() => {}}
        onChangeAvatar={() => {}}
        onOpenPendingModal={() => {}}
        onSessionCreated={onSessionCreated}
      />
    );

    // 点击顶栏「新建会话」：原地右栏展开，无模态弹窗，左栏清单可见
    fireEvent.click(screen.getByTestId('emp-focus-new-session-btn'));
    expect(screen.getByTestId('emp-focus-new-pane')).toBeTruthy();
    expect(screen.getByTestId('emp-focus-session-list')).toBeTruthy();
    expect(screen.queryByTestId('launch-employee-dialog')).toBeNull();

    // 输入首句并提交
    await waitFor(() => {
      expect(screen.getByTestId('ns-kernel-trigger').textContent).toContain('Claude Code');
    });
    const textarea = document.getElementById('new-session-input-box') as HTMLTextAreaElement;
    fireEvent.change(textarea, { target: { value: '整理本周半导体板块资金流' } });
    fireEvent.click(screen.getByTestId('new-session-send'));

    // 原地留在当前员工聚焦页，左栏顶部即刻出现高亮启动条目，右栏承接统一对话流与真实输入框
    await waitFor(() => expect(screen.getByTestId('emp-focus-launching-row')).toBeTruthy());
    expect(screen.getByTestId('emp-focus-launching-row').textContent).toContain(
      '整理本周半导体板块资金流'
    );
    expect(screen.getByTestId('unified-launch-progress')).toBeTruthy();
    expect(screen.getByTestId('emp-focus-composer')).toBeTruthy();
    // 员工聚焦页 claiming 态同样不渲染 composer-blocked、无 head-dual-state 冲突、无叠字
    expect(screen.queryByTestId('composer-blocked')).toBeNull();
    expect(screen.queryByTestId('head-dual-state')).toBeNull();
    expect(screen.getByTestId('composer-launch-wait-hint').textContent).toContain(
      '会话就绪后可继续追问'
    );
    expect((screen.getByTestId('composer-input') as HTMLTextAreaElement).placeholder).toBe(
      '可先在此打字草拟下一句…'
    );
    expect(onSessionCreated).toHaveBeenCalled();
  });

  it('员工聚焦页收到 WS 启动失败推送后即刻退出等待态，原位保留原话并支持编辑重发', async () => {
    const handlers = new Set<(msg: WebSocketMessage) => void>();
    const ws = getWebSocketClient();
    vi.spyOn(ws, 'on').mockImplementation((type, cb) => {
      if (type === MessageType.SESSION_LAUNCH_RESOLVED) handlers.add(cb);
      return () => {
        handlers.delete(cb);
      };
    });

    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        if (url.includes('/api/workbench/agents')) {
          return { ok: true, json: async () => AGENTS_PAYLOAD } as Response;
        }
        if (url.includes('/api/system/directories')) {
          return { ok: true, json: async () => ({ home: '/Users/frago', cwd: '/Users/frago' }) } as Response;
        }
        if (url.includes('/api/workbench/sessions') && init?.method === 'POST') {
          return {
            ok: true,
            json: async () => ({
              handle: 'webui-emp-fail-1',
              agent: 'codex',
              display_name: 'codex',
              cwd: '/Users/frago/.frago/data/stock',
              session_id: null,
              error: null,
              finished: false,
            }),
          } as Response;
        }
        if (url.includes('/api/workbench/sessions/pending/')) {
          return {
            ok: true,
            json: async () => ({
              handle: 'webui-emp-fail-1',
              agent: 'codex',
              display_name: 'codex',
              cwd: '/Users/frago/.frago/data/stock',
              session_id: null,
              error: '冷启动未能完成首句认领',
              finished: true,
            }),
          } as Response;
        }
        if (url.includes('/api/employees/stock/sessions')) {
          return { ok: true, json: async () => ({ sessions: [] }) } as Response;
        }
        return { ok: true, json: async () => ({ items: [], records: [] }) } as Response;
      })
    );

    render(
      <EmployeeFocusWorkspace
        employee={STOCK_EMP}
        workbenchSessions={[]}
        pendingQueueIndex={-1}
        onBackToGrid={() => {}}
        onOpenDetail={() => {}}
        onChangeAvatar={() => {}}
        onOpenPendingModal={() => {}}
      />
    );

    fireEvent.click(screen.getByTestId('emp-focus-new-session-btn'));
    await waitFor(() => {
      expect(screen.getByTestId('ns-kernel-trigger').textContent).toContain('Claude Code');
    });
    const textarea = document.getElementById('new-session-input-box') as HTMLTextAreaElement;
    fireEvent.change(textarea, { target: { value: '请复盘本周医药板块' } });
    fireEvent.click(screen.getByTestId('new-session-send'));

    await waitFor(() => expect(screen.getByTestId('emp-focus-launching-row')).toBeTruthy());

    // 模拟后端推送 SESSION_LAUNCH_RESOLVED 失败事件
    act(() => {
      for (const h of handlers) {
        h({
          type: MessageType.SESSION_LAUNCH_RESOLVED,
          timestamp: new Date().toISOString(),
          data: {
            handle: 'webui-emp-fail-1',
            session_id: null,
            error: '冷启动未能完成首句认领',
            finished: true,
          },
        });
      }
    });

    await waitFor(() => expect(screen.getByTestId('launch-failed-bar')).toBeTruthy());
    expect(screen.getByTestId('launch-error').textContent).toContain('冷启动未能完成首句认领');
    expect(screen.getByTestId('launch-first-message').textContent).toBe('请复盘本周医药板块');
    expect(screen.queryByTestId('emp-focus-composer')).toBeNull();

    // 点击「编辑重发」无损回填原话
    fireEvent.click(screen.getByTestId('launch-back-to-edit'));
    await waitFor(() => expect(screen.getByTestId('emp-focus-new-pane')).toBeTruthy());
    expect((document.getElementById('new-session-input-box') as HTMLTextAreaElement).value).toBe(
      '请复盘本周医药板块'
    );
  });
});
