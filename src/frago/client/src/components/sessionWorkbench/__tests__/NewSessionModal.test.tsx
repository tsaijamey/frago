/**
 * 新建会话对话框里"挑客户端"那一段的用例。
 *
 * 盯五件人真会撞上的事：
 *
 * 1. **名单来自服务端**，不是这里写死的三个名字。写死的话，接新家的人改完 driver 会发现
 *    界面上它根本不出现，而 driver 那侧一点异样都没有。
 * 2. **用不了的那几家不藏**，折在一句话后面，点开看得见为什么用不了——藏掉的话，人只会
 *    以为 frago 不支持它，而真相往往只是没装。
 * 3. **挑了谁就用谁**：创建时送出去的是选中那一家，不是永远的 claude。
 * 4. **编号要等认领的那两家先把这段空窗说在前头**，点完创建才发现要等，人会以为卡住了。
 * 5. **建不起来时留在对话框里**，把话原样摆出来——关掉再弹提示，人打的那段话就没了。
 */

import { describe, expect, it, vi, beforeAll, beforeEach, afterEach } from 'vitest';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';

import NewSessionModal, { type NewSessionDraft } from '../NewSessionModal';
import { useDataStore } from '@/stores/dataStore';
import { resetAgentClientsCache } from '@/hooks/useAgentClients';
import { resetEmployeePickerPrefetch, type EmployeePost } from '@/hooks/useEmployees';
import i18n from '@/i18n';

/**
 * 界面上的字全部走词表了，用例断言的是中文那一份，所以先把语言切到中文。
 *
 * 这一句顺带把另一件事也核了：`zh.json` 里的字必须与从前写死在组件里的逐字相同，
 * 差一个标点，下面这些断言就红。
 */
beforeAll(async () => {
  await i18n.changeLanguage('zh');
});


vi.mock('../../../api/client', () => ({
  getSystemDirectories: async () => ({ home: '/Users/frago', cwd: '/Users/frago/Repos/frago' }),
  browseDirectories: async (path: string) => {
    const at = path || '/Users/frago';
    const tree: Record<string, string[]> = {
      '/Users/frago': ['Repos', 'Documents'],
      '/Users/frago/Repos': ['frago', 'prod-rec-agent-service'],
    };
    return {
      path: at,
      parent: at === '/Users' ? null : at.slice(0, at.lastIndexOf('/')) || '/',
      entries: (tree[at] ?? []).map((name) => ({ name, path: `${at}/${name}` })),
    };
  },
}));

vi.mock('../../../utils/recentDirectories', () => ({
  getRecentDirectories: () => [],
  addRecentDirectory: vi.fn(),
}));

const AGENTS = [
  {
    agent_type: 'claude',
    display_name: 'Claude Code',
    installed: true,
    path: '/usr/local/bin/claude',
    family: 'claude-code',
    selectable: true,
    reason: null,
    id_origin: 'caller' as const,
  },
  {
    agent_type: 'codex',
    display_name: 'Codex CLI',
    installed: true,
    path: '/opt/homebrew/bin/codex',
    family: 'codex',
    selectable: true,
    reason: null,
    id_origin: 'claimed' as const,
  },
  {
    agent_type: 'ghost',
    display_name: 'Ghost CLI',
    installed: true,
    path: '/usr/local/bin/ghost',
    family: null,
    selectable: false,
    reason: '它的会话记录读不进工作台',
    id_origin: 'caller' as const,
  },
];

function jsonResponse(body: unknown, ok = true, status = 200): Response {
  return {
    ok,
    status,
    json: async () => body,
  } as Response;
}

function isEmployeesListUrl(u: string): boolean {
  return u.endsWith('/api/employees') || u.endsWith('/api/employees?view=picker');
}

function parseEmployeeDetailId(u: string): string {
  const after = u.split('/api/employees/')[1] ?? '';
  return decodeURIComponent(after.split('?')[0]);
}

let fetchMock: ReturnType<typeof vi.fn>;
let posted: Array<Record<string, unknown>>;

beforeEach(() => {
  localStorage.clear();
  useDataStore.setState({ employees: [], employeesLoaded: false, employeesVersion: 0 });
  resetAgentClientsCache();
  resetEmployeePickerPrefetch();
  posted = [];
  fetchMock = vi.fn(async (url: string, init?: RequestInit) => {
    const u = String(url);
    if (isEmployeesListUrl(u)) {
      return jsonResponse({ employees: [] });
    }
    if (u.endsWith('/api/workbench/agents')) {
      return jsonResponse({ agents: AGENTS, default: 'claude' });
    }
    if (u.endsWith('/api/workbench/sessions')) {
      const body = JSON.parse(String(init?.body ?? '{}'));
      posted.push(body);
      return jsonResponse({
        handle: body.agent === 'claude' ? 'a-uuid' : 'webui-handle',
        agent: body.agent,
        display_name: body.agent,
        cwd: body.cwd,
        session_id: body.agent === 'claude' ? 'a-uuid' : null,
        error: null,
        finished: false,
      });
    }
    throw new Error(`没料到的请求：${url}`);
  });
  vi.stubGlobal('fetch', fetchMock);
});

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

function open(onCreated = vi.fn()) {
  render(<NewSessionModal isOpen onClose={vi.fn()} onCreated={onCreated} />);
  return onCreated;
}

async function fillFirstMessage(text = '干活') {
  fireEvent.change(await screen.findByPlaceholderText('要它做什么…'), {
    target: { value: text },
  });
}

async function waitForAgentsReady(expectedName = 'Claude Code') {
  await waitFor(() => {
    const trigger = screen.getByTestId('ns-kernel-trigger');
    expect(trigger.textContent).toContain(expectedName);
  });
}

async function openKernelMenu() {
  if (!screen.queryByTestId('ns-kernel-menu')) {
    fireEvent.click(screen.getByTestId('ns-kernel-trigger'));
  }
  return screen.findByTestId('ns-kernel-menu');
}

function openCwdDrawer() {
  if (!screen.queryByTestId('ns-cwd-drawer')) {
    fireEvent.click(screen.getByTestId('ns-cwd-toggle'));
  }
}

describe('NewSessionModal — 第一句话带附件', () => {
  it('截图粘进第一句话就跟着一起发出去，不用等会话起来再补', async () => {
    open();
    await waitForAgentsReady();
    await fillFirstMessage('照这张图改');

    fireEvent.paste(screen.getByTestId('new-session-input'), {
      clipboardData: { files: [new File(['fake-png-bytes'], 'shot.png', { type: 'image/png' })] },
    });
    await waitFor(() => expect(screen.getAllByTestId('new-session-thumb')).toHaveLength(1));

    fireEvent.click(screen.getByText('创建'));
    await waitFor(() => expect(posted).toHaveLength(1));
    expect(posted[0].text).toBe('照这张图改');
    expect((posted[0].images as string[])[0]).toContain('base64');
  });

  it('一个字没打、只有一张图，照样建得出来', async () => {
    open();
    await waitForAgentsReady();
    // 人截了张图想说"看这个"，逼他再补一句废话没有道理。
    expect((screen.getByText('创建') as HTMLButtonElement).disabled).toBe(true);

    fireEvent.paste(screen.getByTestId('new-session-input'), {
      clipboardData: { files: [new File(['fake-png-bytes'], 'shot.png', { type: 'image/png' })] },
    });
    await waitFor(() => expect(screen.getAllByTestId('new-session-thumb')).toHaveLength(1));

    await waitFor(() => expect((screen.getByText('创建') as HTMLButtonElement).disabled).toBe(false));
  });

  it('粘错的那一张能单独拿掉，不必整批重来', async () => {
    open();
    await waitForAgentsReady();

    fireEvent.paste(screen.getByTestId('new-session-input'), {
      clipboardData: { files: [new File(['fake-png-bytes'], 'shot.png', { type: 'image/png' })] },
    });
    await waitFor(() => expect(screen.getAllByTestId('new-session-thumb')).toHaveLength(1));

    fireEvent.click(screen.getByTestId('new-session-remove'));
    await waitFor(() => expect(screen.queryByTestId('new-session-thumb')).toBeNull());
  });
});

describe('NewSessionModal — 挑客户端', () => {
  it('候选来自服务端，不是写死的三个名字', async () => {
    open();
    await waitForAgentsReady();
    await openKernelMenu();
    expect(screen.getByTestId('agent-claude').textContent).toContain('Claude Code');
    expect(screen.getByTestId('agent-codex').textContent).toContain('Codex CLI');
  });

  it('用不了的那一家在下拉菜单里置灰且不可点', async () => {
    open();
    await waitForAgentsReady();
    await openKernelMenu();
    const ghost = screen.getByTestId('agent-ghost') as HTMLButtonElement;
    expect(ghost.disabled).toBe(true);
  });

  it('用不了的那几家在内核下拉里说得出为什么', async () => {
    open();
    await waitForAgentsReady();
    // 收起态不占页面空间
    expect(screen.queryByText(/读不进工作台/)).toBeNull();
    await openKernelMenu();
    expect(screen.getByText(/读不进工作台/)).toBeTruthy();
  });

  it('默认选中服务端建议的那一家', async () => {
    open();
    await waitForAgentsReady();
    await openKernelMenu();
    expect(screen.getByTestId('agent-claude').getAttribute('aria-selected')).toBe('true');
    expect(screen.getByTestId('agent-codex').getAttribute('aria-selected')).toBe('false');
  });

  it('浏览器里存着上次挑的那一家时，默认仍取设置页里的那一家', async () => {
    localStorage.setItem('frago-workbench-last-agent', 'codex');
    open();
    await waitForAgentsReady();
    await openKernelMenu();
    expect(screen.getByTestId('agent-claude').getAttribute('aria-selected')).toBe('true');
    expect(screen.getByTestId('agent-codex').getAttribute('aria-selected')).toBe('false');
  });

  it('设置页配好的默认主 Agent 优先于服务端建议的兜底值', async () => {
    open();
    await waitForAgentsReady();
    await openKernelMenu();
    expect(screen.getByTestId('agent-claude').getAttribute('aria-selected')).toBe('true');
  });

  it('编号要等认领的那一家，先把这段空窗说在前头', async () => {
    open();
    await waitForAgentsReady();
    await openKernelMenu();
    fireEvent.click(screen.getByTestId('agent-codex'));
    expect(screen.getByText(/会话编号由它自己分配/)).toBeTruthy();

    // 编号当场就有的那一家不该多这句话——没有等待却说要等，是另一种谎报。
    await openKernelMenu();
    fireEvent.click(screen.getByTestId('agent-claude'));
    expect(screen.queryByText(/会话编号由它自己分配/)).toBeNull();
  });

  it('挑了谁就把谁送出去，且不把这次的选择写进浏览器记忆', async () => {
    const onCreated = open();
    await waitForAgentsReady();
    await openKernelMenu();
    fireEvent.click(screen.getByTestId('agent-codex'));
    await fillFirstMessage();
    fireEvent.click(screen.getByText('创建'));

    await waitFor(() => expect(posted).toHaveLength(1));
    expect(posted[0].agent).toBe('codex');
    expect(posted[0].text).toBe('干活');
    // 临时切换**不写**浏览器记忆：下次打开仍稳定默认设置页里的那一家。
    expect(localStorage.getItem('frago-workbench-last-agent')).toBeNull();
    // 界面上给临时覆盖微标与一键复原按钮，手误切错了当场能改回来。
    expect(screen.getByTestId('new-session-temp-switch-badge')).toBeTruthy();
    expect(screen.getByTestId('new-session-revert-default')).toBeTruthy();

    // 编号还没有的那条路，把手照原样交出去，NEVER 在这里编一个编号。
    await waitFor(() => expect(onCreated).toHaveBeenCalledTimes(1));
    expect(onCreated.mock.calls[0][0]).toMatchObject({
      handle: 'webui-handle',
      session_id: null,
    });
  });

  it('建不起来时留在对话框里，人打的那段话还在', async () => {
    fetchMock.mockImplementation(async (url: string) => {
      const u = String(url);
      if (isEmployeesListUrl(u)) {
        return jsonResponse({ employees: [] });
      }
      if (u.endsWith('/api/workbench/agents')) {
        return jsonResponse({ agents: AGENTS, default: 'claude' });
      }
      return jsonResponse({ detail: 'Codex CLI 现在挑不了：本机没找到这个命令' }, false, 400);
    });

    const onCreated = open();
    await waitForAgentsReady();
    await fillFirstMessage('别丢了这句话');
    fireEvent.click(screen.getByText('创建'));

    expect(await screen.findByText(/本机没找到这个命令/)).toBeTruthy();
    expect(onCreated).not.toHaveBeenCalled();
    expect((screen.getByPlaceholderText('要它做什么…') as HTMLTextAreaElement).value).toBe(
      '别丢了这句话'
    );
  });

  it('一家可用的都没有时明说，而不是摆一个点了必错的默认值', async () => {
    fetchMock.mockImplementation(async (url: string) => {
      if (isEmployeesListUrl(String(url))) {
        return jsonResponse({ employees: [] });
      }
      return jsonResponse({ agents: [AGENTS[2]], default: null });
    });
    open();
    expect(await screen.findByText(/本机一家可用的 CLI 都没找到/)).toBeTruthy();
  });
});

describe('NewSessionModal — 挑工作目录', () => {
  it('第一次用的人也有路可走：翻目录一层一层点进去', async () => {
    open();
    await waitForAgentsReady();
    openCwdDrawer();

    fireEvent.click(screen.getByTestId('toggle-browse-dirs'));
    expect(await screen.findByText('Repos')).toBeTruthy();

    // 停在哪一层就是选了哪一层，不必再点一次"就用这个"。
    fireEvent.click(screen.getByText('Repos'));
    await waitFor(() =>
      expect((screen.getByPlaceholderText('/absolute/path') as HTMLInputElement).value).toBe(
        '/Users/frago/Repos'
      )
    );
    expect(await screen.findByText('prod-rec-agent-service')).toBeTruthy();
  });

  it('子目录多的时候打字筛得动', async () => {
    open();
    await waitForAgentsReady();
    openCwdDrawer();
    fireEvent.click(screen.getByTestId('toggle-browse-dirs'));
    await screen.findByText('Repos');

    fireEvent.change(screen.getByTestId('browse-filter'), { target: { value: 'doc' } });
    expect(screen.getByText('Documents')).toBeTruthy();
    expect(screen.queryByText('Repos')).toBeNull();
  });

  it('翻到的那一层就是建会话时送出去的工作目录', async () => {
    open();
    await waitForAgentsReady();
    openCwdDrawer();
    fireEvent.click(screen.getByTestId('toggle-browse-dirs'));
    fireEvent.click(await screen.findByText('Repos'));
    await waitFor(() => expect(screen.getByText('frago')).toBeTruthy());
    fireEvent.click(screen.getByText('frago'));

    await fillFirstMessage();
    fireEvent.click(screen.getByText('创建'));
    await waitFor(() => expect(posted).toHaveLength(1));
    expect(posted[0].cwd).toBe('/Users/frago/Repos/frago');
  });
});

describe('NewSessionModal — 敲 / 挑 skill（与详情输入区统一组件能力）', () => {
  it('输入框敲 / 弹出 skill 菜单，回车挑中变成顶部引用签并随创建请求送出', async () => {
    useDataStore.setState({
      skills: [
        {
          name: 'git-push',
          description: '智能分析改动并分组提交推送',
        },
        {
          name: 'frago-local-deploy',
          description: '构建前端并装机重启服务',
        },
      ] as never,
    });

    open();
    await waitForAgentsReady();

    const input = screen.getByTestId('new-session-input') as HTMLTextAreaElement;
    fireEvent.focus(input);
    fireEvent.change(input, { target: { value: '/git', selectionStart: 4 } });

    const menu = await screen.findByTestId('skill-menu');
    expect(menu.textContent).toContain('git-push');
    expect(menu.textContent).not.toContain('frago-local-deploy');

    fireEvent.keyDown(input, { key: 'Enter' });

    expect(screen.queryByTestId('skill-menu')).toBeNull();
    expect(input.value).toBe('');
    expect(screen.getByTestId('new-session-skills').textContent).toContain('/git-push');

    // 只挑了 skill、一个字没打也能创建，并将 skills 一并提交给后端
    fireEvent.click(screen.getByText('创建'));
    await waitFor(() => expect(posted).toHaveLength(1));
    expect(posted[0].skills).toEqual(['git-push']);
  });
});

const EMPLOYEES = [
  {
    member_post_id: 'frago-developer',
    title: 'frago Developer',
    agent_kernel: 'codex',
    description: '负责 frago 仓库功能研发与质量守护。',
    work_scope: '负责 frago 仓库功能研发与质量守护。',
    cwd: '/Users/frago/repos/frago',
    knowledge_domains: ['frago-dev'],
    recipes: [],
    data_slots: ['~/.frago/data/frago-dev'],
    schedule_ids: [],
    active_session_ids: [],
    allowed_commands: [],
    skills: ['frago-local-deploy'],
    color: 'violet',
    created_at: '2026-10-01T00:00:00Z',
    updated_at: '2026-11-01T00:00:00Z',
    data_summary: {
      slot_count: 1,
      entry_count: 4,
      slots: [{ slot_path: '~/.frago/data/frago-dev', exists: true, entry_count: 4 }],
    },
  },
  {
    member_post_id: 'stock',
    title: 'A 股双均线研究员',
    agent_kernel: 'claude',
    description: '盯盘、回测与调仓归档。',
    work_scope: '盯盘、回测与调仓归档。',
    cwd: '/Users/frago/.frago/data/stock',
    knowledge_domains: [],
    recipes: ['a_stock_dma'],
    data_slots: ['~/.frago/data/stock'],
    schedule_ids: [],
    active_session_ids: [],
    allowed_commands: [],
    skills: [],
    color: 'amber',
    created_at: '2026-10-01T00:00:00Z',
    updated_at: '2026-11-01T00:00:00Z',
    data_summary: {
      slot_count: 1,
      entry_count: 2,
      slots: [{ slot_path: '~/.frago/data/stock', exists: true, entry_count: 2 }],
    },
  },
];

describe('NewSessionModal — 选择 Employee 创建员工会话（主入口）', () => {
  beforeEach(() => {
    fetchMock.mockImplementation(async (url: string, init?: RequestInit) => {
      const u = String(url);
      if (isEmployeesListUrl(u)) {
        return jsonResponse({ employees: EMPLOYEES });
      }
      if (u.includes('/api/employees/')) {
        const id = parseEmployeeDetailId(u);
        const emp = EMPLOYEES.find((e) => e.member_post_id === id) ?? EMPLOYEES[0];
        return jsonResponse({
          employee: emp,
          managed_data: {
            member_post_id: emp.member_post_id,
            data_slots: [
              {
                slot_path: emp.data_slots[0],
                resolved_path: emp.cwd,
                exists: true,
                total_count: emp.data_summary.entry_count,
                entries: [],
              },
            ],
            knowledge_domains: emp.knowledge_domains,
            recipes: emp.recipes,
          },
          business_context_block: `<frago-employee id="${emp.member_post_id}" title="${emp.title}">业务语境原文</frago-employee>`,
        });
      }
      if (u.endsWith('/api/workbench/agents')) {
        return jsonResponse({ agents: AGENTS, default: 'claude' });
      }
      if (u.endsWith('/api/workbench/sessions')) {
        const body = JSON.parse(String(init?.body ?? '{}'));
        posted.push(body);
        return jsonResponse({
          handle: 'emp-handle',
          agent: body.agent,
          display_name: body.agent,
          cwd: body.cwd,
          session_id: null,
          error: null,
          finished: false,
        });
      }
      throw new Error(`没料到的请求：${url}`);
    });
  });

  it('有员工编制时默认选中第一位员工，自动对齐内核、目录、预设 skill 并可展开预览业务语境', async () => {
    const onCreated = open();
    const devCard = await screen.findByTestId('new-session-employee-frago-developer');
    await waitFor(() => expect(devCard.getAttribute('aria-checked')).toBe('true'));

    // 内核跟随设置页的「默认主 Agent」（claude），**不**被该员工历史记的 codex 顶掉：
    await waitForAgentsReady('Claude Code');
    // 工作目录仍对齐到该员工那一栏。
    openCwdDrawer();
    await waitFor(() =>
      expect((screen.getByPlaceholderText('/absolute/path') as HTMLInputElement).value).toBe(
        '/Users/frago/repos/frago'
      )
    );
    expect(screen.getByTestId('new-session-skills').textContent).toContain('/frago-local-deploy');

    // 可展开查看自动注入的业务语境块
    const ctxBtn = await screen.findByTestId('employee-context-toggle');
    fireEvent.click(ctxBtn);
    expect(await screen.findByText(/业务语境原文/)).toBeTruthy();

    await fillFirstMessage('检查当前状态');
    fireEvent.click(screen.getByText('创建'));

    await waitFor(() => expect(posted).toHaveLength(1));
    expect(posted[0]).toMatchObject({
      // 未专配的岗位跟随默认主 Agent，送出去的就是它，不是该员工历史记的 codex。
      agent: 'claude',
      cwd: '/Users/frago/repos/frago',
      text: '检查当前状态',
      skills: ['frago-local-deploy'],
      employee: 'frago-developer',
    });

    await waitFor(() => expect(onCreated).toHaveBeenCalledTimes(1));
    expect(onCreated.mock.calls[0][0]).toMatchObject({
      handle: 'emp-handle',
      employee_id: 'frago-developer',
      employee_title: 'frago Developer',
      employee_color: 'violet',
    });
  });

  it('可切换到「普通会话」以不带员工身份创建会话', async () => {
    open();
    await screen.findByTestId('new-session-employee-frago-developer');

    fireEvent.click(screen.getByTestId('new-session-employee-plain'));
    expect(screen.getByTestId('new-session-employee-plain').getAttribute('aria-checked')).toBe(
      'true'
    );
    expect(screen.queryByTestId('employee-context-toggle')).toBeNull();

    await fillFirstMessage('普通任务');
    fireEvent.click(screen.getByText('创建'));

    await waitFor(() => expect(posted).toHaveLength(1));
    expect(posted[0].employee).toBeUndefined();
    expect(localStorage.getItem('frago-workbench-last-employee')).toBe('');
  });

  it('有 100 个员工时优先展示 6 个快捷胶囊 + 置顶普通会话，从下拉挑中非前 6 立即进入优先区且刷新后保持', async () => {
    const hundredEmployees = Array.from({ length: 100 }, (_, i) => {
      const idx = String(i + 1).padStart(3, '0');
      const ts = Date.UTC(2026, 10, 17, 0, 0, 0) - i * 60_000;
      return {
        ...EMPLOYEES[0],
        member_post_id: `emp-${idx}`,
        title: `专职员工 ${idx}`,
        description: `负责第 ${idx} 号业务线`,
        last_used_at: new Date(ts).toISOString(),
      };
    });
    fetchMock.mockImplementation(async (url: string, init?: RequestInit) => {
      const u = String(url);
      if (isEmployeesListUrl(u)) {
        return jsonResponse({ employees: hundredEmployees });
      }
      if (u.includes('/api/employees/')) {
        const id = parseEmployeeDetailId(u);
        const emp = hundredEmployees.find((e) => e.member_post_id === id) ?? hundredEmployees[0];
        return jsonResponse({
          employee: emp,
          managed_data: {
            member_post_id: emp.member_post_id,
            data_slots: [],
            knowledge_domains: [],
            recipes: [],
          },
          business_context_block: `<frago-employee id="${emp.member_post_id}">${emp.title}</frago-employee>`,
        });
      }
      if (u.endsWith('/api/workbench/agents')) {
        return jsonResponse({ agents: AGENTS, default: 'claude' });
      }
      if (u.endsWith('/api/workbench/sessions')) {
        const body = JSON.parse(String(init?.body ?? '{}'));
        posted.push(body);
        return jsonResponse({
          handle: 'emp-handle',
          agent: body.agent,
          display_name: body.agent,
          cwd: body.cwd,
          session_id: null,
          error: null,
          finished: false,
        });
      }
      throw new Error(`没料到的请求：${url}`);
    });

    const view = render(
      <NewSessionModal isOpen onClose={vi.fn()} onCreated={vi.fn()} />
    );
    const trigger = await screen.findByTestId('employee-picker-trigger');
    expect(trigger.textContent).toContain('全部 100 个');

    // 优先展示区正好露 6 个（emp-001 ~ emp-006）
    const quickGrid = await screen.findByTestId('new-session-quick-employees');
    const quickButtons = quickGrid.querySelectorAll('[role="radio"]');
    expect(quickButtons).toHaveLength(6);
    expect(
      Array.from(quickButtons).map((el) => el.getAttribute('data-testid'))
    ).toEqual([
      'new-session-employee-emp-001',
      'new-session-employee-emp-002',
      'new-session-employee-emp-003',
      'new-session-employee-emp-004',
      'new-session-employee-emp-005',
      'new-session-employee-emp-006',
    ]);

    // 顶栏不会把第 88 号员工直接平铺出来撑爆页面
    expect(screen.queryByTestId('new-session-employee-emp-088')).toBeNull();
    // 「普通会话」始终置顶可见
    expect(screen.getByTestId('new-session-employee-plain')).toBeTruthy();

    // 打开可搜索下拉面板，输入 088 过滤并挑中第 88 号员工
    fireEvent.click(trigger);
    const searchInput = await screen.findByTestId('employee-picker-search');
    fireEvent.change(searchInput, { target: { value: '088' } });

    const item88 = await screen.findByTestId('picker-employee-emp-088');
    expect(screen.queryByTestId('picker-employee-emp-001')).toBeNull();
    fireEvent.click(item88);

    // 挑中后下拉收起，且第 88 号员工被提升到优先展示区第 1 位并处于选中态
    expect(screen.queryByTestId('employee-picker-popover')).toBeNull();
    const promoted = await screen.findByTestId('new-session-employee-emp-088');
    expect(promoted.getAttribute('aria-checked')).toBe('true');

    // 模拟刷新页面后重新挂载组件：emp-088 依然保留在优先展示区第 1 位
    view.unmount();
    render(<NewSessionModal isOpen onClose={vi.fn()} onCreated={vi.fn()} />);
    const reloadedGrid = await screen.findByTestId('new-session-quick-employees');
    await waitFor(() => {
      const ids = Array.from(reloadedGrid.querySelectorAll('[role="radio"]')).map((el) =>
        el.getAttribute('data-testid')
      );
      expect(ids[0]).toBe('new-session-employee-emp-088');
      expect(ids).toHaveLength(6);
    });
  });

  it('无本地 localStorage 时仍严格按服务端 last_used_at 降序展示最近选用的前 6 名员工', async () => {
    const baseMs = Date.UTC(2026, 10, 17, 8, 0, 0);
    // 故意按非时间顺序给出数组，验证前端按 last_used_at 降序排序
    const unordered = [
      { ...EMPLOYEES[0], member_post_id: 'emp-old', title: 'Old', last_used_at: new Date(baseMs - 900_000).toISOString() },
      { ...EMPLOYEES[0], member_post_id: 'emp-never', title: 'Never', last_used_at: null },
      { ...EMPLOYEES[0], member_post_id: 'emp-3', title: 'Third', last_used_at: new Date(baseMs - 200_000).toISOString() },
      { ...EMPLOYEES[0], member_post_id: 'emp-1', title: 'First', last_used_at: new Date(baseMs).toISOString() },
      { ...EMPLOYEES[0], member_post_id: 'emp-5', title: 'Fifth', last_used_at: new Date(baseMs - 400_000).toISOString() },
      { ...EMPLOYEES[0], member_post_id: 'emp-2', title: 'Second', last_used_at: new Date(baseMs - 100_000).toISOString() },
      { ...EMPLOYEES[0], member_post_id: 'emp-6', title: 'Sixth', last_used_at: new Date(baseMs - 500_000).toISOString() },
      { ...EMPLOYEES[0], member_post_id: 'emp-4', title: 'Fourth', last_used_at: new Date(baseMs - 300_000).toISOString() },
    ];
    fetchMock.mockImplementation(async (url: string) => {
      const u = String(url);
      if (isEmployeesListUrl(u)) {
        return jsonResponse({ employees: unordered });
      }
      if (u.includes('/api/employees/')) {
        const emp = unordered[3];
        return jsonResponse({
          employee: emp,
          managed_data: {
            member_post_id: emp.member_post_id,
            data_slots: [],
            knowledge_domains: [],
            recipes: [],
          },
          business_context_block: '<frago-employee>ctx</frago-employee>',
        });
      }
      if (u.endsWith('/api/workbench/agents')) {
        return jsonResponse({ agents: AGENTS, default: 'claude' });
      }
      throw new Error(`没料到的请求：${url}`);
    });

    open();
    const grid = await screen.findByTestId('new-session-quick-employees');
    const ids = Array.from(grid.querySelectorAll('[role="radio"]')).map((el) =>
      el.getAttribute('data-testid')
    );
    expect(ids).toEqual([
      'new-session-employee-emp-1',
      'new-session-employee-emp-2',
      'new-session-employee-emp-3',
      'new-session-employee-emp-4',
      'new-session-employee-emp-5',
      'new-session-employee-emp-6',
    ]);
  });

  it('在普通会话模式下于输入框敲 @ 选择员工：自动切回员工会话模式并在输入框顶部渲染 EmployeeQuote', async () => {
    open();
    await screen.findByTestId('new-session-employee-frago-developer');

    // 先切到普通会话模式
    fireEvent.click(screen.getByTestId('new-session-employee-plain'));
    expect(screen.getByTestId('new-session-employee-plain').getAttribute('aria-checked')).toBe(
      'true'
    );

    const input = screen.getByTestId('new-session-input') as HTMLTextAreaElement;
    fireEvent.focus(input);
    fireEvent.change(input, { target: { value: '@sto', selectionStart: 4 } });

    const menu = await screen.findByTestId('employee-menu');
    expect(menu.getAttribute('data-directive-trigger')).toBe('@');
    expect(menu.textContent).toContain('A 股双均线研究员');

    fireEvent.keyDown(input, { key: 'Enter' });

    expect(screen.queryByTestId('employee-menu')).toBeNull();
    expect(input.value).toBe('');
    expect(screen.getByTestId('employee-quote').getAttribute('data-employee')).toBe('stock');
    expect(screen.getByTestId('new-session-employee-stock').getAttribute('aria-checked')).toBe(
      'true'
    );
  });
});

describe('NewSessionModal — W7-1 五态防闪现、全局缓存 SWR、C2/C3/C5 与错误降级', () => {
  const PICKER_EMPLOYEES = EMPLOYEES.map(({ data_summary: _omit, ...rest }) => rest);

  it('M1-1 / M3-1: <150ms 快响应停在 loading-silent 等高透明占位，绝不挂载骨架屏且不隐藏员工占位', async () => {
    vi.useFakeTimers();
    let resolveEmp!: (res: Response) => void;
    fetchMock.mockImplementation((url: string) => {
      const u = String(url);
      if (isEmployeesListUrl(u)) {
        return new Promise<Response>((resolve) => {
          resolveEmp = resolve;
        });
      }
      if (u.endsWith('/api/workbench/agents')) {
        return Promise.resolve(jsonResponse({ agents: AGENTS, default: 'claude' }));
      }
      return Promise.reject(new Error(`unexpected: ${u}`));
    });

    open();

    // t = 0ms：处于 loading-silent，占位存在，骨架屏未挂载，绝不误显为无员工旧页
    const silent = screen.getByTestId('new-session-employee-silent');
    expect(silent.getAttribute('aria-busy')).toBe('true');
    expect(silent.className).toContain('md:min-h-[356px]');
    expect(screen.queryByTestId('new-session-employee-skeleton')).toBeNull();
    expect(screen.queryByTestId('new-session-employee-section')).toBeNull();

    // t = 80ms（<150ms）：接口返回，直接进入 ready-employees，全程零骨架挂载
    await act(async () => {
      await vi.advanceTimersByTimeAsync(80);
      resolveEmp(jsonResponse({ employees: PICKER_EMPLOYEES }));
      await Promise.resolve();
      await Promise.resolve();
    });

    expect(screen.queryByTestId('new-session-employee-skeleton')).toBeNull();
    expect(screen.queryByTestId('new-session-employee-silent')).toBeNull();
    expect(screen.getByTestId('new-session-employee-section')).toBeTruthy();
    // 确认请求的是轻视图 ?view=picker
    expect(
      fetchMock.mock.calls.some(([u]) => String(u).endsWith('/api/employees?view=picker'))
    ).toBe(true);
  });

  it('M3-2: 170ms 临界响应在 150ms 淡入骨架屏，并遵守 200ms 最短展示退出防抖（t=350ms 切出）', async () => {
    vi.useFakeTimers();
    let resolveEmp!: (res: Response) => void;
    fetchMock.mockImplementation((url: string) => {
      const u = String(url);
      if (isEmployeesListUrl(u)) {
        return new Promise<Response>((resolve) => {
          resolveEmp = resolve;
        });
      }
      if (u.endsWith('/api/workbench/agents')) {
        return Promise.resolve(jsonResponse({ agents: AGENTS, default: 'claude' }));
      }
      return Promise.reject(new Error(`unexpected: ${u}`));
    });

    open();

    // t = 149ms：仍在 loading-silent
    await act(async () => {
      await vi.advanceTimersByTimeAsync(149);
    });
    expect(screen.queryByTestId('new-session-employee-skeleton')).toBeNull();

    // t = 150ms：淡入骨架屏，含 role/aria/sr-only/C3 占位
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1);
    });
    const skeleton = screen.getByTestId('new-session-employee-skeleton');
    expect(skeleton.getAttribute('role')).toBe('status');
    expect(skeleton.getAttribute('aria-live')).toBe('polite');
    expect(skeleton.getAttribute('aria-busy')).toBe('true');
    expect(skeleton.textContent).toContain('正在读取员工列表');
    expect(screen.getByTestId('new-session-employee-skeleton-c3')).toBeTruthy();

    // t = 170ms：接口返回（骨架刚展示 20ms < 200ms），必须继续保持骨架直至补足 200ms
    await act(async () => {
      await vi.advanceTimersByTimeAsync(20);
      resolveEmp(jsonResponse({ employees: PICKER_EMPLOYEES }));
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(screen.getByTestId('new-session-employee-skeleton')).toBeTruthy();
    expect(screen.queryByTestId('new-session-employee-section')).toBeNull();

    // t = 340ms（展示 190ms）：仍在防抖期
    await act(async () => {
      await vi.advanceTimersByTimeAsync(170);
    });
    expect(screen.getByTestId('new-session-employee-skeleton')).toBeTruthy();

    // t = 350ms（展示满 200ms）：原地切换为真实员工区并带轻柔切入类
    await act(async () => {
      await vi.advanceTimersByTimeAsync(10);
    });
    expect(screen.queryByTestId('new-session-employee-skeleton')).toBeNull();
    const section = screen.getByTestId('new-session-employee-section');
    expect(section.className).toContain('ns-emp-content-fade');
  });

  it('M3-3 + 条件 C3 预判: localStorage 为空串时省略 C3 占位；4000ms 出现慢加载轻提示，返回后立即切出', async () => {
    vi.useFakeTimers();
    localStorage.setItem('frago-workbench-last-employee', '');
    let resolveEmp!: (res: Response) => void;
    fetchMock.mockImplementation((url: string) => {
      const u = String(url);
      if (isEmployeesListUrl(u)) {
        return new Promise<Response>((resolve) => {
          resolveEmp = resolve;
        });
      }
      if (u.endsWith('/api/workbench/agents')) {
        return Promise.resolve(jsonResponse({ agents: AGENTS, default: 'claude' }));
      }
      return Promise.reject(new Error(`unexpected: ${u}`));
    });

    open();
    // 占位高度为不含 C3 的 276/316/536px 档位
    expect(screen.getByTestId('new-session-employee-silent').className).toContain('md:min-h-[276px]');

    await act(async () => {
      await vi.advanceTimersByTimeAsync(150);
    });
    expect(screen.getByTestId('new-session-employee-skeleton')).toBeTruthy();
    expect(screen.queryByTestId('new-session-employee-skeleton-c3')).toBeNull();
    expect(screen.queryByTestId('new-session-employee-slow-hint')).toBeNull();

    // t = 4000ms：顶行右侧出现轻提示
    await act(async () => {
      await vi.advanceTimersByTimeAsync(3850);
    });
    expect(screen.getByTestId('new-session-employee-slow-hint').textContent).toContain(
      '读取略慢，仍在获取员工列表…'
    );

    // 返回后（展示远超 200ms）立即切出，无多余等待
    await act(async () => {
      resolveEmp(jsonResponse({ employees: PICKER_EMPLOYEES }));
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(screen.queryByTestId('new-session-employee-skeleton')).toBeNull();
    expect(screen.getByTestId('new-session-employee-section')).toBeTruthy();
  });

  it('M3-4: t=50ms 快速关闭/卸载时彻底清理所有定时器，无 React 状态告警', async () => {
    vi.useFakeTimers();
    const errorSpy = vi.spyOn(console, 'error').mockImplementation(() => {});
    fetchMock.mockImplementation((url: string) => {
      const u = String(url);
      if (isEmployeesListUrl(u)) {
        return new Promise<Response>(() => {});
      }
      if (u.endsWith('/api/workbench/agents')) {
        return Promise.resolve(jsonResponse({ agents: AGENTS, default: 'claude' }));
      }
      return Promise.reject(new Error(`unexpected: ${u}`));
    });

    const view = render(<NewSessionModal isOpen onClose={vi.fn()} onCreated={vi.fn()} />);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(50);
    });
    view.unmount();

    await act(async () => {
      await vi.advanceTimersByTimeAsync(10_000);
    });
    expect(errorSpy).not.toHaveBeenCalled();
    errorSpy.mockRestore();
  });

  it('M1-2 / AC-1 / AC-8: 命中 useDataStore 热缓存时 0ms 同步直出员工页，后台 SWR 失败不回退', async () => {
    useDataStore.getState().setEmployees(PICKER_EMPLOYEES);
    fetchMock.mockImplementation(async (url: string) => {
      const u = String(url);
      if (isEmployeesListUrl(u)) {
        return jsonResponse({ detail: 'temporary 503' }, false, 503);
      }
      if (u.endsWith('/api/workbench/agents')) {
        return jsonResponse({ agents: AGENTS, default: 'claude' });
      }
      throw new Error(`unexpected: ${u}`);
    });

    open();

    // 首帧同步直出，无 silent、无 skeleton
    expect(screen.getByTestId('new-session-employee-section')).toBeTruthy();
    expect(screen.queryByTestId('new-session-employee-silent')).toBeNull();
    expect(screen.queryByTestId('new-session-employee-skeleton')).toBeNull();

    // 后台 SWR 报错后依然稳态保留员工区，不退回 error-timeout
    await waitFor(() =>
      expect(
        fetchMock.mock.calls.some(([u]) => String(u).endsWith('/api/employees?view=picker'))
      ).toBe(true)
    );
    expect(screen.getByTestId('new-session-employee-section')).toBeTruthy();
    expect(screen.queryByTestId('new-session-employee-error')).toBeNull();
  });

  it('C2: 记忆员工被删除后，后台 SWR 返回最新清单自动安全回退首位可用员工且不丢用户输入', async () => {
    localStorage.setItem('frago-workbench-last-employee', 'deleted-emp');
    useDataStore.getState().setEmployees([
      { ...PICKER_EMPLOYEES[0], member_post_id: 'deleted-emp', title: '已删员工' },
      PICKER_EMPLOYEES[1],
    ]);

    let resolveSwr!: (res: Response) => void;
    fetchMock.mockImplementation((url: string) => {
      const u = String(url);
      if (isEmployeesListUrl(u)) {
        return new Promise<Response>((resolve) => {
          resolveSwr = resolve;
        });
      }
      if (u.endsWith('/api/workbench/agents')) {
        return Promise.resolve(jsonResponse({ agents: AGENTS, default: 'claude' }));
      }
      return Promise.reject(new Error(`unexpected: ${u}`));
    });

    open();
    await waitFor(() =>
      expect(
        screen.getByTestId('new-session-employee-deleted-emp').getAttribute('aria-checked')
      ).toBe('true')
    );

    // 用户输入草稿与自定义目录
    await fillFirstMessage('不要丢掉我的草稿');
    openCwdDrawer();
    const dirInput = screen.getByPlaceholderText('/absolute/path') as HTMLInputElement;
    fireEvent.change(dirInput, { target: { value: '/custom/work/dir' } });

    // 后台 SWR 返回 deleted-emp 已不存在，仅剩 stock
    await act(async () => {
      resolveSwr(jsonResponse({ employees: [PICKER_EMPLOYEES[1]] }));
      await Promise.resolve();
      await Promise.resolve();
    });

    await waitFor(() =>
      expect(screen.getByTestId('new-session-employee-stock').getAttribute('aria-checked')).toBe(
        'true'
      )
    );
    expect((screen.getByPlaceholderText('要它做什么…') as HTMLTextAreaElement).value).toBe(
      '不要丢掉我的草稿'
    );
    expect(dirInput.value).toBe('/custom/work/dir');
  });

  it('C3: 后台 SWR 延迟到达时，绝不覆盖用户当次手选员工、引擎、目录或首句草稿', async () => {
    useDataStore.getState().setEmployees(PICKER_EMPLOYEES);
    let resolveSwr!: (res: Response) => void;
    fetchMock.mockImplementation((url: string) => {
      const u = String(url);
      if (isEmployeesListUrl(u)) {
        return new Promise<Response>((resolve) => {
          resolveSwr = resolve;
        });
      }
      if (u.endsWith('/api/workbench/agents')) {
        return Promise.resolve(jsonResponse({ agents: AGENTS, default: 'claude' }));
      }
      return Promise.reject(new Error(`unexpected: ${u}`));
    });

    open();
    await waitForAgentsReady();

    // 用户手动切选 stock、手选 codex、手改目录、输入草稿
    fireEvent.click(screen.getByTestId('new-session-employee-stock'));
    await openKernelMenu();
    fireEvent.click(screen.getByTestId('agent-codex'));
    openCwdDrawer();
    const dirInput = screen.getByPlaceholderText('/absolute/path') as HTMLInputElement;
    fireEvent.change(dirInput, { target: { value: '/my/manual/path' } });
    await fillFirstMessage('手动输入的任务');

    // 后台 SWR 返回更新后的列表（含 updated last_used_at）
    await act(async () => {
      resolveSwr(
        jsonResponse({
          employees: PICKER_EMPLOYEES.map((e) => ({
            ...e,
            last_used_at: '2026-11-28T10:00:00Z',
          })),
        })
      );
      await Promise.resolve();
      await Promise.resolve();
    });

    expect(screen.getByTestId('new-session-employee-stock').getAttribute('aria-checked')).toBe(
      'true'
    );
    expect(screen.getByTestId('ns-kernel-trigger').textContent).toContain('Codex CLI');
    expect(dirInput.value).toBe('/my/manual/path');
    expect((screen.getByPlaceholderText('要它做什么…') as HTMLTextAreaElement).value).toBe(
      '手动输入的任务'
    );
  });

  it('C5 / AC-5: 默认折叠态发 0 次详情请求且无假 0 计数；仅展开时按需请求 ?include_available=false 并显示局部骨架', async () => {
    let resolveDetail!: (res: Response) => void;
    const detailCalls: string[] = [];
    fetchMock.mockImplementation((url: string) => {
      const u = String(url);
      if (isEmployeesListUrl(u)) {
        return Promise.resolve(jsonResponse({ employees: PICKER_EMPLOYEES }));
      }
      if (u.includes('/api/employees/')) {
        detailCalls.push(u);
        return new Promise<Response>((resolve) => {
          resolveDetail = resolve;
        });
      }
      if (u.endsWith('/api/workbench/agents')) {
        return Promise.resolve(jsonResponse({ agents: AGENTS, default: 'claude' }));
      }
      return Promise.reject(new Error(`unexpected: ${u}`));
    });

    open();
    const toggle = await screen.findByTestId('employee-context-toggle');

    // 折叠态：0 次详情请求，且绝不显示虚假 0 计数
    expect(detailCalls).toHaveLength(0);
    expect(toggle.textContent).not.toMatch(/0\s*(个|folder|entr|domain|recipe)/i);

    // 点击展开：发起 1 次带 ?include_available=false 的按需请求并展示局部骨架
    fireEvent.click(toggle);
    expect(detailCalls).toEqual(['/api/employees/frago-developer?include_available=false']);
    expect(screen.getByTestId('employee-context-skeleton')).toBeTruthy();

    // 详情返回：替换局部骨架并显示真实语境与计数
    await act(async () => {
      resolveDetail(
        jsonResponse({
          employee: PICKER_EMPLOYEES[0],
          managed_data: {
            member_post_id: 'frago-developer',
            data_slots: [
              {
                slot_path: '~/.frago/data/frago-dev',
                resolved_path: '/Users/frago/.frago/data/frago-dev',
                exists: true,
                total_count: 4,
                entries: [],
              },
            ],
            knowledge_domains: ['frago-dev'],
            recipes: [],
          },
          business_context_block: '<frago-employee id="frago-developer">真实业务语境</frago-employee>',
        })
      );
      await Promise.resolve();
      await Promise.resolve();
    });

    expect(screen.queryByTestId('employee-context-skeleton')).toBeNull();
    expect(screen.getByText(/真实业务语境/)).toBeTruthy();
  });

  it('M5-1: HTTP 200 空员工数组进入 ready-empty，干净隐藏员工区无报错无骨架，五引擎可直接建会话', async () => {
    open();
    await waitForAgentsReady();
    await waitFor(() => {
      expect(screen.queryByTestId('new-session-employee-silent')).toBeNull();
      expect(screen.queryByTestId('new-session-employee-skeleton')).toBeNull();
      expect(screen.queryByTestId('new-session-employee-error')).toBeNull();
      expect(screen.queryByTestId('new-session-employee-section')).toBeNull();
    });

    await fillFirstMessage('无员工普通任务');
    fireEvent.click(screen.getByText('创建'));
    await waitFor(() => expect(posted).toHaveLength(1));
    expect(posted[0].employee).toBeUndefined();
  });

  it('M5-2 / M5-4: HTTP 500 呈现非阻断错误降级卡（无堆栈裸露、重试按钮中性描边），且不点兜底也可直接建普通会话', async () => {
    fetchMock.mockImplementation(async (url: string, init?: RequestInit) => {
      const u = String(url);
      if (isEmployeesListUrl(u)) {
        return jsonResponse(
          { detail: 'Traceback (most recent call last): File "employees.py" line 99' },
          false,
          500
        );
      }
      if (u.endsWith('/api/workbench/agents')) {
        return jsonResponse({ agents: AGENTS, default: 'claude' });
      }
      if (u.endsWith('/api/workbench/sessions')) {
        const body = JSON.parse(String(init?.body ?? '{}'));
        posted.push(body);
        return jsonResponse({
          handle: 'plain-after-500',
          agent: body.agent,
          display_name: body.agent,
          cwd: body.cwd,
          session_id: 'plain-after-500',
          error: null,
          finished: false,
        });
      }
      throw new Error(`unexpected: ${u}`);
    });

    open();
    const errCard = await screen.findByTestId('new-session-employee-error');
    expect(errCard.className).toContain('bg-accent-error-10');
    expect(errCard.className).toContain('border-accent-error-border');
    expect(errCard.textContent).toContain('暂时未能获取员工列表');
    // 严禁裸露原始堆栈
    expect(errCard.textContent).not.toContain('Traceback');
    expect(errCard.textContent).not.toContain('employees.py');

    // M5-4: 重试按钮遵守单屏单一品牌绿纪律（中性描边，非 bg-accent-primary）
    const retryBtn = screen.getByTestId('new-session-employee-retry');
    expect(retryBtn.className).toContain('border-border-strong');
    expect(retryBtn.className).not.toContain('bg-accent-primary');

    // 点击「直接使用基础引擎新建会话」收起为单行轻提示条
    fireEvent.click(screen.getByTestId('new-session-employee-fallback-plain'));
    expect(screen.queryByTestId('new-session-employee-error')).toBeNull();
    expect(screen.getByTestId('new-session-employee-fallback-bar').textContent).toContain(
      '员工列表暂未加载'
    );

    // 五引擎全程可用并能成功提交普通会话
    await fillFirstMessage('报错兜底普通任务');
    fireEvent.click(screen.getByText('创建'));
    await waitFor(() => expect(posted).toHaveLength(1));
    expect(posted[0].employee).toBeUndefined();
    expect(posted[0].agent).toBe('claude');
  });

  it('M5-3: 请求挂起超过 8000ms 硬超时切换告警橙降级卡；恢复后点重试经 loading-silent 回到 ready-employees', async () => {
    vi.useFakeTimers();
    let shouldFailHang = true;
    let resolveRetry!: (res: Response) => void;
    fetchMock.mockImplementation((url: string) => {
      const u = String(url);
      if (isEmployeesListUrl(u)) {
        if (shouldFailHang) {
          return new Promise<Response>(() => {});
        }
        return new Promise<Response>((resolve) => {
          resolveRetry = resolve;
        });
      }
      if (u.endsWith('/api/workbench/agents')) {
        return Promise.resolve(jsonResponse({ agents: AGENTS, default: 'claude' }));
      }
      return Promise.reject(new Error(`unexpected: ${u}`));
    });

    open();

    // 推进至 8000ms 硬超时
    await act(async () => {
      await vi.advanceTimersByTimeAsync(8000);
      await Promise.resolve();
    });

    const timeoutCard = screen.getByTestId('new-session-employee-error');
    expect(timeoutCard.className).toContain('bg-accent-warning-10');
    expect(timeoutCard.className).toContain('border-accent-warning-border');
    expect(timeoutCard.textContent).toContain('获取员工列表超时');

    // 恢复接口并点击「重新加载」：先回到 loading-silent，再快速成功进入 ready-employees
    shouldFailHang = false;
    fireEvent.click(screen.getByTestId('new-session-employee-retry'));
    expect(screen.getByTestId('new-session-employee-silent')).toBeTruthy();

    await act(async () => {
      resolveRetry(jsonResponse({ employees: PICKER_EMPLOYEES }));
      await Promise.resolve();
      await Promise.resolve();
    });

    expect(screen.getByTestId('new-session-employee-section')).toBeTruthy();
    expect(screen.queryByTestId('new-session-employee-error')).toBeNull();
  });
});

describe('NewSessionModal — 后台刷新不清空用户输入（PM-RELEASE-20261221-NEW-TASK-MODAL-REFRESH-1）', () => {
  const LOCKED_DEV: EmployeePost = {
    ...EMPLOYEES[0],
  } as unknown as EmployeePost;

  const LOCKED_STOCK: EmployeePost = {
    ...EMPLOYEES[1],
  } as unknown as EmployeePost;

  beforeEach(() => {
    useDataStore.setState({
      skills: [
        {
          name: 'frago-local-deploy',
          description: '构建前端并重启本机服务',
          file_path: '/skills/frago-local-deploy/SKILL.md',
        },
        {
          name: 'git-push',
          description: '分组提交并推送改动',
          file_path: '/skills/git-push/SKILL.md',
        },
      ] as never,
    });
  });

  it('用例 1（锁定模式后台刷新保护）：新 lockedEmployee 引用到达时 100% 保留正文、图片、文档、内核、目录与技能', async () => {
    const { rerender } = render(
      <NewSessionModal
        isOpen
        lockedEmployee={{ ...LOCKED_DEV }}
        onClose={vi.fn()}
        onCreated={vi.fn()}
      />
    );
    await waitForAgentsReady('Claude Code');

    // 1. 输入正文
    const input = screen.getByTestId('new-session-input') as HTMLTextAreaElement;
    fireEvent.change(input, { target: { value: '请帮我排查 8093 弹窗刷新问题' } });

    // 2. 附加图片与文档
    fireEvent.paste(input, {
      clipboardData: {
        files: [
          new File(['fake-png-bytes'], 'bug.png', { type: 'image/png' }),
          new File(['report content'], 'spec.md', { type: 'text/markdown' }),
        ],
      },
    });
    await waitFor(() => {
      expect(screen.getAllByTestId('new-session-thumb')).toHaveLength(1);
      expect(screen.getAllByTestId('new-session-doc')).toHaveLength(1);
    });

    // 3. 临时切换内核到 Codex CLI
    await openKernelMenu();
    fireEvent.click(screen.getByTestId('agent-codex'));
    expect(screen.getByTestId('ns-kernel-trigger').textContent).toContain('Codex CLI');
    expect(screen.getByTestId('new-session-temp-switch-badge')).toBeTruthy();

    // 4. 展开工作目录抽屉并手动更改目录
    openCwdDrawer();
    const cwdInput = screen.getByPlaceholderText('/absolute/path') as HTMLInputElement;
    fireEvent.change(cwdInput, { target: { value: '/Users/frago/Repos/custom-dir' } });

    // 5. 手动通过 / 追加技能标签
    fireEvent.focus(input);
    fireEvent.change(input, {
      target: { value: '请帮我排查 8093 弹窗刷新问题 /git', selectionStart: 23 },
    });
    await screen.findByTestId('skill-menu');
    fireEvent.keyDown(input, { key: 'Enter' });
    expect(screen.getByTestId('new-session-skills').textContent).toContain('/frago-local-deploy');
    expect(screen.getByTestId('new-session-skills').textContent).toContain('/git-push');
    const draftAfterSkill = input.value;

    // 模拟每 30 秒轮询 / 窗口重新聚焦 / 关闭系统文件选择器后传入全新对象引用的同员工
    rerender(
      <NewSessionModal
        isOpen
        lockedEmployee={{ ...LOCKED_DEV, skills: [...(LOCKED_DEV.skills ?? [])] }}
        onClose={vi.fn()}
        onCreated={vi.fn()}
      />
    );

    // 断言全部输入与选态 100% 保留，且目录抽屉未意外折叠
    expect((screen.getByTestId('new-session-input') as HTMLTextAreaElement).value).toBe(
      draftAfterSkill
    );
    expect(screen.getAllByTestId('new-session-thumb')).toHaveLength(1);
    expect(screen.getAllByTestId('new-session-doc')).toHaveLength(1);
    expect(screen.getByTestId('ns-kernel-trigger').textContent).toContain('Codex CLI');
    expect(screen.getByTestId('new-session-temp-switch-badge')).toBeTruthy();
    expect(screen.getByTestId('ns-cwd-drawer')).toBeTruthy();
    expect((screen.getByPlaceholderText('/absolute/path') as HTMLInputElement).value).toBe(
      '/Users/frago/Repos/custom-dir'
    );
    expect(screen.getByTestId('new-session-skills').textContent).toContain('/frago-local-deploy');
    expect(screen.getByTestId('new-session-skills').textContent).toContain('/git-push');

    // 若 Settings 修改了该员工默认目录，但用户已手动改过目录，也不覆盖用户手改值
    rerender(
      <NewSessionModal
        isOpen
        lockedEmployee={{ ...LOCKED_DEV, cwd: '/Users/frago/Repos/updated-default' }}
        onClose={vi.fn()}
        onCreated={vi.fn()}
      />
    );
    expect((screen.getByPlaceholderText('/absolute/path') as HTMLInputElement).value).toBe(
      '/Users/frago/Repos/custom-dir'
    );
  });

  it('用例 1b（细粒度无损同步）：用户未改目录时，员工默认目录经 Settings 变更会温和同步且不丢草稿', async () => {
    const { rerender } = render(
      <NewSessionModal
        isOpen
        lockedEmployee={{ ...LOCKED_DEV }}
        onClose={vi.fn()}
        onCreated={vi.fn()}
      />
    );
    await waitForAgentsReady('Claude Code');
    const input = screen.getByTestId('new-session-input') as HTMLTextAreaElement;
    fireEvent.change(input, { target: { value: '正在编辑的任务说明' } });

    rerender(
      <NewSessionModal
        isOpen
        lockedEmployee={{ ...LOCKED_DEV, cwd: '/Users/frago/Repos/new-emp-cwd' }}
        onClose={vi.fn()}
        onCreated={vi.fn()}
      />
    );

    expect((screen.getByTestId('new-session-input') as HTMLTextAreaElement).value).toBe(
      '正在编辑的任务说明'
    );
    expect(screen.getByTestId('ns-cwd-toggle').textContent).toContain('~/Repos/new-emp-cwd');
  });

  it('用例 2（技能目录刷新保护）：锁定模式与全局模式下 setSkills 推送新数组引用不清空正文、附件与选态', async () => {
    // 场景 A：锁定员工模式（初始技能目录为空，模拟敲 / 懒加载或 WS 推送补齐）
    useDataStore.setState({ skills: [] });
    const lockedView = render(
      <NewSessionModal
        isOpen
        lockedEmployee={{ ...LOCKED_DEV }}
        onClose={vi.fn()}
        onCreated={vi.fn()}
      />
    );
    await waitForAgentsReady('Claude Code');

    const lockedInput = screen.getByTestId('new-session-input') as HTMLTextAreaElement;
    fireEvent.change(lockedInput, { target: { value: '锁定模式下正在输入的正文 /' } });
    fireEvent.paste(lockedInput, {
      clipboardData: { files: [new File(['img'], 'locked.png', { type: 'image/png' })] },
    });
    await waitFor(() => expect(screen.getAllByTestId('new-session-thumb')).toHaveLength(1));

    await openKernelMenu();
    fireEvent.click(screen.getByTestId('agent-codex'));
    openCwdDrawer();
    fireEvent.change(screen.getByPlaceholderText('/absolute/path'), {
      target: { value: '/Users/frago/Repos/locked-manual' },
    });

    // 模拟 WS DATA_SKILLS / 敲 / 懒加载写入全新技能数组
    act(() => {
      useDataStore.getState().setSkills([
        {
          name: 'frago-local-deploy',
          description: '异步补齐的部署说明',
          file_path: '/skills/frago-local-deploy/SKILL.md',
          icon: null,
        },
        {
          name: 'git-push',
          description: '异步补齐的推送说明',
          file_path: '/skills/git-push/SKILL.md',
          icon: null,
        },
      ]);
    });

    expect((screen.getByTestId('new-session-input') as HTMLTextAreaElement).value).toBe(
      '锁定模式下正在输入的正文 /'
    );
    expect(screen.getAllByTestId('new-session-thumb')).toHaveLength(1);
    expect(screen.getByTestId('ns-kernel-trigger').textContent).toContain('Codex CLI');
    expect((screen.getByPlaceholderText('/absolute/path') as HTMLInputElement).value).toBe(
      '/Users/frago/Repos/locked-manual'
    );
    expect(screen.getByTestId('new-session-skills').textContent).toContain('/frago-local-deploy');

    lockedView.unmount();

    // 场景 B：全局模式（选中员工、改内核改目录、输入正文与附件后收到技能目录推送）
    fetchMock.mockImplementation(async (url: string) => {
      const u = String(url);
      if (isEmployeesListUrl(u)) {
        return jsonResponse({ employees: EMPLOYEES });
      }
      if (u.endsWith('/api/workbench/agents')) {
        return jsonResponse({ agents: AGENTS, default: 'claude' });
      }
      throw new Error(`unexpected: ${u}`);
    });
    useDataStore.setState({ skills: [], employees: [], employeesLoaded: false, employeesVersion: 0 });
    resetEmployeePickerPrefetch();

    render(<NewSessionModal isOpen onClose={vi.fn()} onCreated={vi.fn()} />);
    await waitForAgentsReady('Claude Code');
    const stockBtn = await screen.findByTestId('new-session-employee-stock');
    fireEvent.click(stockBtn);
    expect(stockBtn.getAttribute('aria-checked')).toBe('true');

    const globalInput = screen.getByTestId('new-session-input') as HTMLTextAreaElement;
    fireEvent.change(globalInput, { target: { value: '全局模式下正在输入的提示词' } });
    fireEvent.paste(globalInput, {
      clipboardData: { files: [new File(['img'], 'global.png', { type: 'image/png' })] },
    });
    await waitFor(() => expect(screen.getAllByTestId('new-session-thumb')).toHaveLength(1));

    await openKernelMenu();
    fireEvent.click(screen.getByTestId('agent-codex'));
    openCwdDrawer();
    fireEvent.change(screen.getByPlaceholderText('/absolute/path'), {
      target: { value: '/Users/frago/Repos/global-manual' },
    });

    act(() => {
      useDataStore.getState().setDataFromPush({
        version: 99,
        skills: [
          {
            name: 'brand-new-skill',
            description: '新推送的技能',
            file_path: '/skills/brand-new/SKILL.md',
            icon: null,
          },
        ],
      });
    });

    expect((screen.getByTestId('new-session-input') as HTMLTextAreaElement).value).toBe(
      '全局模式下正在输入的提示词'
    );
    expect(screen.getAllByTestId('new-session-thumb')).toHaveLength(1);
    expect(screen.getByTestId('new-session-employee-stock').getAttribute('aria-checked')).toBe(
      'true'
    );
    expect(screen.getByTestId('ns-kernel-trigger').textContent).toContain('Codex CLI');
    expect((screen.getByPlaceholderText('/absolute/path') as HTMLInputElement).value).toBe(
      '/Users/frago/Repos/global-manual'
    );
  });

  it('用例 3（真实切换仍干净重置）：关闭重开、切换锁定员工与传入新 initialDraft 均干净重置且不跨员工串稿', async () => {
    const { rerender } = render(
      <NewSessionModal
        isOpen
        lockedEmployee={LOCKED_DEV}
        onClose={vi.fn()}
        onCreated={vi.fn()}
      />
    );
    await waitForAgentsReady('Claude Code');

    const input = screen.getByTestId('new-session-input') as HTMLTextAreaElement;
    fireEvent.change(input, { target: { value: '发给 Developer 的旧草稿' } });
    fireEvent.paste(input, {
      clipboardData: { files: [new File(['img'], 'old.png', { type: 'image/png' })] },
    });
    await waitFor(() => expect(screen.getAllByTestId('new-session-thumb')).toHaveLength(1));
    await openKernelMenu();
    fireEvent.click(screen.getByTestId('agent-codex'));

    // 3a. 关闭再重开（isOpen: true → false → true）→ 干净重置
    rerender(
      <NewSessionModal
        isOpen={false}
        lockedEmployee={LOCKED_DEV}
        onClose={vi.fn()}
        onCreated={vi.fn()}
      />
    );
    rerender(
      <NewSessionModal
        isOpen
        lockedEmployee={LOCKED_DEV}
        onClose={vi.fn()}
        onCreated={vi.fn()}
      />
    );
    await waitForAgentsReady('Claude Code');
    expect((screen.getByTestId('new-session-input') as HTMLTextAreaElement).value).toBe('');
    expect(screen.queryByTestId('new-session-thumb')).toBeNull();
    expect(screen.getByTestId('ns-kernel-trigger').textContent).toContain('Claude Code');
    expect(screen.queryByTestId('new-session-temp-switch-badge')).toBeNull();

    // 3b. 再次输入草稿并附图片后，切换到另一位员工（member_post_id 变化）→ 干净重置，不跨员工串稿
    fireEvent.change(screen.getByTestId('new-session-input'), {
      target: { value: '切员工前的残留草稿' },
    });
    fireEvent.paste(screen.getByTestId('new-session-input'), {
      clipboardData: { files: [new File(['img'], 'bleed.png', { type: 'image/png' })] },
    });
    await waitFor(() => expect(screen.getAllByTestId('new-session-thumb')).toHaveLength(1));

    rerender(
      <NewSessionModal
        isOpen
        lockedEmployee={LOCKED_STOCK}
        onClose={vi.fn()}
        onCreated={vi.fn()}
      />
    );
    expect((screen.getByTestId('new-session-input') as HTMLTextAreaElement).value).toBe('');
    expect(screen.queryByTestId('new-session-thumb')).toBeNull();
    expect(screen.getByTestId('ns-cwd-toggle').textContent).toContain('~/.frago/data/stock');
    expect(screen.queryByTestId('new-session-skills')).toBeNull();

    // 3c. 传入新 initialDraft（启动失败「编辑重发」）→ 完整回填草稿与附件
    const retryDraft: NewSessionDraft = {
      text: '失败重试的原话',
      images: [{ id: 'retry-img-1', name: 'retry.png', dataUrl: 'data:image/png;base64,AA==' }],
      documents: [
        {
          id: 'retry-doc-1',
          name: 'brief.md',
          size: 128,
          dataUrl: 'data:text/markdown;base64,IyBoZWxsbw==',
        },
      ],
      cwd: '/Users/frago/Repos/retry-cwd',
      agent: 'codex',
    };
    rerender(
      <NewSessionModal
        isOpen
        lockedEmployee={LOCKED_STOCK}
        initialDraft={retryDraft}
        onClose={vi.fn()}
        onCreated={vi.fn()}
      />
    );
    expect((screen.getByTestId('new-session-input') as HTMLTextAreaElement).value).toBe(
      '失败重试的原话'
    );
    expect(screen.getAllByTestId('new-session-thumb')).toHaveLength(1);
    expect(screen.getAllByTestId('new-session-doc')).toHaveLength(1);
    expect(screen.getByTestId('ns-cwd-toggle').textContent).toContain('~/Repos/retry-cwd');
    expect(screen.getByTestId('ns-kernel-trigger').textContent).toContain('Codex CLI');

    // 3d. 在编辑重发草稿上继续编辑后，即使父组件重渲染传入同内容新引用的 initialDraft，也不回滚用户新编辑
    fireEvent.change(screen.getByTestId('new-session-input'), {
      target: { value: '失败重试的原话 + 补充说明' },
    });
    rerender(
      <NewSessionModal
        isOpen
        lockedEmployee={{ ...LOCKED_STOCK }}
        initialDraft={{
          ...retryDraft,
          images: [...retryDraft.images],
          documents: [...retryDraft.documents],
        }}
        onClose={vi.fn()}
        onCreated={vi.fn()}
      />
    );
    expect((screen.getByTestId('new-session-input') as HTMLTextAreaElement).value).toBe(
      '失败重试的原话 + 补充说明'
    );
  });
});
