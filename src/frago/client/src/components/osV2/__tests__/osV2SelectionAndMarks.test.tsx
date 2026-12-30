/**
 * osV2SelectionAndMarks.test.tsx — WebUI 2.0 划选浮动按钮四件套、Portal 实底挂载、
 * 跨会话交接账、文档伴读抽屉协同与移除 Show 提示条的专项回归测试。
 */

import { useSyncExternalStore } from 'react';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import i18n from '@/i18n';
import type { WorkbenchSession } from '@/hooks/useWorkbenchSessions';
import type { SendTrail, WorkbenchRecord } from '@/hooks/useWorkbenchRecords';
import type { WorkbenchMark } from '@/hooks/useSessionMarks';
import { resetSessionMarksHandover } from '@/hooks/useSessionMarksAndBranch';
import { resetInFlightRegistry } from '@/commands/inFlightRegistry';
import { useSessionLedgerStore } from '@/stores/sessionLedgerStore';
import OsV2TaskFocusCanvas from '../OsV2TaskFocusCanvas';

beforeAll(async () => {
  await i18n.changeLanguage('zh');
});

const NOW = Date.now();
const MAIN_SID = 'aaaa1111-1111-4111-8111-111111111111';
const CHILD_SID = 'bbbb2222-2222-4222-8222-222222222222';
const DOC_PATH = '/Users/frago/Repos/frago/README.md';

const trailsStore = vi.hoisted(() => {
  let list: SendTrail[] = [];
  const subs = new Set<() => void>();
  return {
    get: () => list,
    set(next: SendTrail[]) {
      list = next;
      subs.forEach((fn) => fn());
    },
    subscribe(fn: () => void) {
      subs.add(fn);
      return () => subs.delete(fn);
    },
  };
});

const outboundStore = vi.hoisted(() => {
  let list: Array<{ id: string; text: string; attachments: number; state: 'on_its_way' | 'queued' }> = [];
  const subs = new Set<() => void>();
  return {
    get: () => list,
    set(next: typeof list) {
      list = next;
      subs.forEach((fn) => fn());
    },
    subscribe(fn: () => void) {
      subs.add(fn);
      return () => subs.delete(fn);
    },
  };
});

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
      }
    >
);

const mockApi = vi.hoisted(() => ({
  getSessionMarks: vi.fn(),
  putSessionMarks: vi.fn(),
  startBranch: vi.fn(),
  closeBranch: vi.fn(),
  probeSessionPath: vi.fn(),
  getSessionFileContent: vi.fn(),
  getSessionFileAnnotations: vi.fn(),
  getSessionFiles: vi.fn(),
  revealSessionPath: vi.fn(),
}));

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
    outbound: useSyncExternalStore(outboundStore.subscribe, outboundStore.get),
    deliveredAt: null,
    trails: useSyncExternalStore(trailsStore.subscribe, trailsStore.get),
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
  getSessionMarks: (...a: unknown[]) => mockApi.getSessionMarks(...a),
  putSessionMarks: (...a: unknown[]) => mockApi.putSessionMarks(...a),
  startBranch: (...a: unknown[]) => mockApi.startBranch(...a),
  closeBranch: (...a: unknown[]) => mockApi.closeBranch(...a),
  probeSessionPath: (...a: unknown[]) => mockApi.probeSessionPath(...a),
  getSessionFileContent: (...a: unknown[]) => mockApi.getSessionFileContent(...a),
  getSessionFileAnnotations: (...a: unknown[]) => mockApi.getSessionFileAnnotations(...a),
  getSessionFiles: (...a: unknown[]) => mockApi.getSessionFiles(...a),
  revealSessionPath: (...a: unknown[]) => mockApi.revealSessionPath(...a),
}));

function makeSession(id: string, over: Partial<WorkbenchSession> = {}): WorkbenchSession {
  return {
    session_id: id,
    family: 'claude-code',
    title: `Task ${id.slice(0, 4)}`,
    directory: '/Users/frago/Repos/frago',
    created_at: NOW - 60_000,
    last_active_at: NOW - 10_000,
    last_reply_at: NOW - 10_000,
    agent_paths: [],
    status: 'done',
    digest_done: null,
    digest_stuck: null,
    origin: 'human',
    parent_session_id: null,
    ...over,
  };
}

function makeSay(sid: string, id: string, text: string, seq = 1): WorkbenchRecord {
  return {
    id,
    session_id: sid,
    group_id: null,
    seq,
    ts: NOW - 30_000 + seq * 1_000,
    kind: 'agent.say',
    agent_path: [],
    payload: { text },
    raw_available: false,
  };
}

function selectTextNode(node: Text, start: number, end: number) {
  const range = document.createRange();
  range.setStart(node, start);
  range.setEnd(node, end);
  range.getBoundingClientRect = () =>
    ({
      left: 240,
      top: 180,
      right: 420,
      bottom: 204,
      width: 180,
      height: 24,
      x: 240,
      y: 180,
      toJSON: () => {},
    }) as DOMRect;
  const sel = document.getSelection();
  sel?.removeAllRanges();
  sel?.addRange(range);
  fireEvent.pointerUp(document);
}

function findTextNodeContaining(root: ParentNode, needle: string): Text {
  const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
  let cur = walker.nextNode();
  while (cur) {
    if ((cur.nodeValue ?? '').includes(needle)) return cur as Text;
    cur = walker.nextNode();
  }
  throw new Error(`Text node containing "${needle}" not found`);
}

function stubStreamRects() {
  const scroll = document.getElementById('record-stream-scroll');
  if (scroll) {
    scroll.getBoundingClientRect = () =>
      ({
        left: 0,
        top: 0,
        right: 900,
        bottom: 700,
        width: 900,
        height: 700,
        x: 0,
        y: 0,
        toJSON: () => {},
      }) as DOMRect;
  }
}

const fetchMock = vi.fn();

beforeEach(() => {
  resetSessionMarksHandover();
  resetInFlightRegistry();
  useSessionLedgerStore.getState().reset();
  trailsStore.set([]);
  outboundStore.set([]);
  for (const k of Object.keys(mockRecordsBySid)) delete mockRecordsBySid[k];
  for (const k of Object.keys(mockObserverBySid)) delete mockObserverBySid[k];

  Object.values(mockApi).forEach((fn) => fn.mockReset());
  mockApi.getSessionMarks.mockResolvedValue({ version: 1, marks: [] });
  mockApi.putSessionMarks.mockImplementation(async (_sid: string, body: unknown) => body);
  mockApi.closeBranch.mockResolvedValue({
    parent_session_id: MAIN_SID,
    child_session_id: CHILD_SID,
    closed_at: NOW,
    closed_by: 'bring-back',
    mark_updated: true,
  });
  mockApi.probeSessionPath.mockResolvedValue({ is_file: false, resolved: null, size: null });
  mockApi.getSessionFileContent.mockResolvedValue({
    path: DOC_PATH,
    text: '# Frago\n\nDocument body line',
    size: 28,
    truncated: false,
    reason: null,
  });
  mockApi.getSessionFileAnnotations.mockResolvedValue({
    annotations: [],
    trace_path: '/tmp/file-annotations.json',
  });
  mockApi.getSessionFiles.mockResolvedValue({ files: [] });

  fetchMock.mockReset();
  fetchMock.mockImplementation(async (url: string) => {
    const u = String(url);
    if (u.endsWith('/send')) {
      return { ok: true, json: async () => ({ status: 'done' }) };
    }
    return { ok: true, json: async () => ({}) };
  });
  vi.stubGlobal('fetch', fetchMock as unknown as typeof fetch);
});

afterEach(() => {
  document.getSelection()?.removeAllRanges();
  resetSessionMarksHandover();
  resetInFlightRegistry();
  useSessionLedgerStore.getState().reset();
  vi.unstubAllGlobals();
});

describe('WebUI 2.0 L3 划选浮动按钮四件套与 Portal 隔离', () => {
  it('在对话正文划选松手后，浮标通过 Portal 挂载到 document.body（脱离 .v2-l3-main），右侧伴随栏移除摘要卡且划选不触发浮标，主区进展页签补通同源观察者', async () => {
    mockRecordsBySid[MAIN_SID] = [
      makeSay(MAIN_SID, 'r1', '第一条核心结论需要进一步核验，详见正文说明。'),
    ];
    mockObserverBySid[MAIN_SID] = {
      status: 'active',
      anchor: '主对话区进展页签应消费同源旁路观察者阶段目标',
      phase_goal: '主对话区进展页签应消费同源旁路观察者阶段目标',
      tail: { kind: 'now', text: '正在校验单路观察者透传' },
    };

    render(
      <div className="osv2-shell">
        <OsV2TaskFocusCanvas
          sessionId={MAIN_SID}
          session={makeSession(MAIN_SID)}
          siblingSessions={[]}
          isIndependent={false}
          onSelectSibling={vi.fn()}
        />
      </div>
    );

    stubStreamRects();
    const l3Main = screen.getByTestId('v2-l3-main');

    // 1. 右侧不再显示冲突的「Summary / 摘要」观察者卡片
    expect(screen.queryByTestId('v2-l3-observer-card')).toBeNull();

    // 2. 在右侧伴随栏（文件卡）划选：严禁弹出划选浮标
    const filesCard = screen.getByTestId('v2-l3-files-card');
    const asideText = findTextNodeContaining(filesCard, '本场尚未改动文件');
    await act(async () => {
      selectTextNode(asideText, 0, 6);
      await new Promise((r) => setTimeout(r, 15));
    });
    expect(screen.queryByTestId('selection-quote')).toBeNull();

    // 3. 在对话正文划选：浮标出现且直接挂在 document.body，不在 .v2-l3-main 玻璃容器内
    const bodyText = findTextNodeContaining(l3Main, '第一条核心结论需要进一步核验');
    await act(async () => {
      selectTextNode(bodyText, 0, 12);
      await new Promise((r) => setTimeout(r, 15));
    });

    const floating = await screen.findByTestId('selection-quote');
    expect(floating.parentElement).toBe(document.body);
    expect(l3Main.contains(floating)).toBe(false);
    expect(floating.className).toContain('z-[55]');
    expect(screen.getByTestId('selection-quote-btn')).toBeTruthy();
    expect(screen.getByTestId('selection-stack-btn')).toBeTruthy();
    expect(screen.getByTestId('selection-branch-btn')).toBeTruthy();
    expect(screen.queryByTestId('selection-preview-btn')).toBeNull();

    // 4. 切换主对话区顶部「进展」页签：完整呈现单路同源旁路观察者阶段目标
    const progressBtn = screen.getByTestId('lens-watcher');
    await act(async () => {
      fireEvent.click(progressBtn);
    });
    expect(l3Main.textContent).toContain('主对话区进展页签应消费同源旁路观察者阶段目标');
  });

  it('划选真实文件路径时浮现第 4 颗预览按钮，点击就地打开 Portal 版 FileViewer（脱离 .v2-l3-main）', async () => {
    mockRecordsBySid[MAIN_SID] = [
      makeSay(MAIN_SID, 'r1', `请查看文件 ${DOC_PATH} 里的配置说明。`),
    ];
    mockApi.probeSessionPath.mockResolvedValue({
      is_file: true,
      resolved: DOC_PATH,
      size: 1024,
    });

    render(
      <div className="osv2-shell">
        <OsV2TaskFocusCanvas
          sessionId={MAIN_SID}
          session={makeSession(MAIN_SID)}
          siblingSessions={[]}
          isIndependent={false}
          onSelectSibling={vi.fn()}
        />
      </div>
    );

    stubStreamRects();
    const l3Main = screen.getByTestId('v2-l3-main');
    const pathNode = findTextNodeContaining(l3Main, DOC_PATH);
    const start = (pathNode.nodeValue ?? '').indexOf(DOC_PATH);

    await act(async () => {
      selectTextNode(pathNode, start, start + DOC_PATH.length);
      await new Promise((r) => setTimeout(r, 15));
    });

    const previewBtn = await screen.findByTestId('selection-preview-btn');
    await act(async () => {
      fireEvent.click(previewBtn);
    });

    const viewer = await screen.findByTestId('file-viewer');
    expect(viewer.parentElement).toBe(document.body);
    expect(l3Main.contains(viewer)).toBe(false);
  });

  it('引用发出后即使立刻卸载 L3 画布（模拟切走会话），L3 账本落定时仍跨会话完成引用留痕', async () => {
    let resolveSend!: (v: unknown) => void;
    fetchMock.mockImplementation((url: string) => {
      if (String(url).endsWith('/send')) {
        return new Promise((resolve) => {
          resolveSend = resolve;
        });
      }
      return Promise.resolve({ ok: true, json: async () => ({}) });
    });

    mockRecordsBySid[MAIN_SID] = [
      makeSay(MAIN_SID, 'r1', '这段关键方案需要记住并在发出后落盘留痕。'),
    ];

    const { unmount } = render(
      <div className="osv2-shell">
        <OsV2TaskFocusCanvas
          sessionId={MAIN_SID}
          session={makeSession(MAIN_SID)}
          siblingSessions={[]}
          isIndependent={false}
          onSelectSibling={vi.fn()}
        />
      </div>
    );

    stubStreamRects();
    const l3Main = screen.getByTestId('v2-l3-main');
    const bodyNode = findTextNodeContaining(l3Main, '这段关键方案需要记住');
    await act(async () => {
      selectTextNode(bodyNode, 0, 10);
      await new Promise((r) => setTimeout(r, 15));
    });

    await act(async () => {
      fireEvent.click(await screen.findByTestId('selection-quote-btn'));
    });

    expect(screen.getByTestId('text-quote-preview').textContent).toContain('这段关键方案需要记住');
    expect(mockApi.putSessionMarks).not.toHaveBeenCalled();

    const input = screen.getByTestId('composer-input') as HTMLTextAreaElement;
    await act(async () => {
      fireEvent.change(input, { target: { value: '请按此推进' } });
    });
    await act(async () => {
      fireEvent.click(screen.getByTestId('composer-send'));
    });

    // 模拟用户在 2.0 中刚点发送就切走任务，导致 OsV2TaskFocusCanvas 立刻卸载
    unmount();

    // 随后服务端 /send 应答到达，账本把意图置为 settled
    await act(async () => {
      resolveSend({ ok: true, json: async () => ({ status: 'done' }) });
      await Promise.resolve();
    });

    await waitFor(() => {
      expect(mockApi.putSessionMarks).toHaveBeenCalledWith(
        MAIN_SID,
        expect.objectContaining({
          version: 1,
          marks: expect.arrayContaining([
            expect.objectContaining({
              kind: 'quote',
              record_id: 'r1',
              text: '这段关键方案需要记住',
            }),
          ]),
        })
      );
    });
  });

  it('暂存删除弹出 OS 2.0 避让 Dock 的 Portal 撤销条，且打开文档伴读抽屉时右侧伴随栏让位并亮起底栏「暂存 N」胶囊', async () => {
    const stacked: WorkbenchMark = {
      id: 'mk_stack_v2',
      kind: 'stack',
      record_id: 'r1',
      text: '待跟进的暂存条目',
      occurrence: 0,
      note: '先记一下',
      used: false,
      created_at: NOW - 5_000,
      used_at: null,
    };
    mockApi.getSessionMarks.mockResolvedValue({ version: 1, marks: [stacked] });
    mockRecordsBySid[MAIN_SID] = [
      makeSay(MAIN_SID, 'r1', `请看文档 [README.md](file://${DOC_PATH})，并处理待跟进的暂存条目。`),
    ];

    render(
      <div className="osv2-shell">
        <OsV2TaskFocusCanvas
          sessionId={MAIN_SID}
          session={makeSession(MAIN_SID)}
          siblingSessions={[]}
          isIndependent={false}
          onSelectSibling={vi.fn()}
        />
      </div>
    );

    // 点击文档链接打开 L3 内联伴读抽屉
    const docLink = await screen.findByRole('link', { name: 'README.md' });
    await act(async () => {
      fireEvent.click(docLink);
    });

    // 伴读抽屉开启：外层布局切至 has-cite-drawer（让位右侧伴随栏），底栏出现「暂存 1」小胶囊
    expect(screen.getByTestId('cite-preview-drawer')).toBeTruthy();
    expect(document.querySelector('.v2-l3-layout.has-cite-drawer')).toBeTruthy();

    const stackPill = await screen.findByTestId('composer-stack-pill');
    await act(async () => {
      fireEvent.click(stackPill);
    });

    // Portal 弹出的 StackPopover 挂在 document.body 且不会关闭文档伴读抽屉
    const popover = await screen.findByTestId('stack-popover');
    expect(popover.parentElement).toBe(document.body);
    expect(screen.getByTestId('cite-preview-drawer')).toBeTruthy();

    // 进入单条态删除：出现带 is-osv2 的 Portal 撤销条，点撤销恢复
    const rowMain = screen.getByTestId('stack-list-row').querySelector('.sp-row-main')!;
    await act(async () => {
      fireEvent.click(rowMain);
    });
    await act(async () => {
      fireEvent.click(screen.getByTestId('stack-popover-delete'));
    });

    const toast = await screen.findByTestId('stack-delete-toast');
    expect(toast.parentElement).toBe(document.body);
    expect(toast.className).toContain('is-osv2');

    await act(async () => {
      fireEvent.click(screen.getByTestId('stack-toast-undo'));
    });
    expect(screen.queryByTestId('stack-delete-toast')).toBeNull();
    expect(await screen.findByTestId('composer-stack-pill')).toBeTruthy();
  });

  it('分支发起原地提示「已在新会话处理 · 打开」，分支子会话点击「带回主线」跨 key 卸载重挂回填并在主线发出后双向收口', async () => {
    mockRecordsBySid[MAIN_SID] = [
      makeSay(MAIN_SID, 'r1', '这个旁支问题可以单独拉出一条分支深挖。'),
    ];
    mockRecordsBySid[CHILD_SID] = [
      makeSay(CHILD_SID, 'c1', '分支排查结论：确认为代理超时导致。'),
    ];
    mockApi.startBranch.mockResolvedValue({
      handle: CHILD_SID,
      agent: 'claude',
      display_name: 'Claude Code',
      cwd: '/Users/frago/Repos/frago',
      session_id: CHILD_SID,
      error: null,
      finished: false,
      text: '…',
      title: '深挖旁支超时',
      recorded: true,
      mark_saved: true,
      mark_id: 'mk_branch_v2',
    });

    const onOpenSession = vi.fn();
    const { rerender } = render(
      <div className="osv2-shell">
        <OsV2TaskFocusCanvas
          key={MAIN_SID}
          sessionId={MAIN_SID}
          session={makeSession(MAIN_SID)}
          siblingSessions={[]}
          isIndependent={false}
          onSelectSibling={vi.fn()}
          onOpenSession={onOpenSession}
        />
      </div>
    );

    stubStreamRects();
    const l3Main = screen.getByTestId('v2-l3-main');
    const bodyNode = findTextNodeContaining(l3Main, '这个旁支问题可以单独拉出');
    await act(async () => {
      selectTextNode(bodyNode, 0, 8);
      await new Promise((r) => setTimeout(r, 15));
    });

    await act(async () => {
      fireEvent.click(await screen.findByTestId('selection-branch-btn'));
    });
    const noteInput = await screen.findByTestId('selection-branch-input');
    await act(async () => {
      fireEvent.change(noteInput, { target: { value: '帮我查一下超时原因' } });
    });
    await act(async () => {
      fireEvent.click(screen.getByTestId('selection-branch-save'));
    });

    // 主线不跳走，输入框上方出现统一 ComposerNotice「已在新会话处理：深挖旁支超时 · 打开」
    await waitFor(() =>
      expect(screen.getByTestId('composer-notice').textContent).toContain('已在新会话处理：深挖旁支超时')
    );
    expect(onOpenSession).not.toHaveBeenCalled();

    fireEvent.click(screen.getByTestId('composer-notice-action'));
    expect(onOpenSession).toHaveBeenCalledWith(CHILD_SID);

    // 切入分支子会话（全新 key 挂载），点击「带回主线」
    onOpenSession.mockClear();
    rerender(
      <div className="osv2-shell">
        <OsV2TaskFocusCanvas
          key={CHILD_SID}
          sessionId={CHILD_SID}
          session={makeSession(CHILD_SID, {
            parent_session_id: MAIN_SID,
            relation: { kind: 'branch', closed: false },
          })}
          siblingSessions={[]}
          isIndependent={false}
          onSelectSibling={vi.fn()}
          onOpenSession={onOpenSession}
        />
      </div>
    );

    const bringBackBtn = await screen.findByTestId('composer-bring-back');
    await act(async () => {
      fireEvent.click(bringBackBtn);
    });
    expect(onOpenSession).toHaveBeenCalledWith(MAIN_SID);

    // 切回父主线（全新 key 挂载），自动带回分支最后一条结论至引用卡，发出后双向收口
    rerender(
      <div className="osv2-shell">
        <OsV2TaskFocusCanvas
          key={MAIN_SID}
          sessionId={MAIN_SID}
          session={makeSession(MAIN_SID)}
          siblingSessions={[]}
          isIndependent={false}
          onSelectSibling={vi.fn()}
          onOpenSession={onOpenSession}
        />
      </div>
    );

    await waitFor(() =>
      expect(screen.getByTestId('text-quote-preview').textContent).toContain(
        '分支排查结论：确认为代理超时导致。'
      )
    );
    expect(mockApi.closeBranch).not.toHaveBeenCalled();

    await act(async () => {
      fireEvent.change(screen.getByTestId('composer-input'), { target: { value: '收到，已收口' } });
    });
    await act(async () => {
      fireEvent.click(screen.getByTestId('composer-send'));
    });

    await waitFor(() =>
      expect(mockApi.closeBranch).toHaveBeenCalledWith(MAIN_SID, CHILD_SID, 'bring-back')
    );
  });

  it('OS 2.0 L3 发送消息落进记录流后，不再渲染「Your message moved up · Show」提示条', async () => {
    mockRecordsBySid[MAIN_SID] = [makeSay(MAIN_SID, 'r1', '你好')];
    outboundStore.set([{ id: 'out-1', text: '收到', attachments: 0, state: 'on_its_way' }]);
    trailsStore.set([
      {
        id: 'out-1',
        text: '收到',
        attachments: 0,
        recordId: null,
        midTurn: false,
        steps: { on_its_way: NOW },
      },
    ]);

    render(
      <div className="osv2-shell">
        <OsV2TaskFocusCanvas
          sessionId={MAIN_SID}
          session={makeSession(MAIN_SID)}
          siblingSessions={[]}
          isIndependent={false}
          onSelectSibling={vi.fn()}
        />
      </div>
    );

    expect(screen.getByTestId('composer-outbound')).toBeTruthy();

    await act(async () => {
      outboundStore.set([]);
      trailsStore.set([
        {
          id: 'out-1',
          text: '收到',
          attachments: 0,
          recordId: 'r-new',
          midTurn: false,
          steps: { on_its_way: NOW, in_the_session: NOW + 1 },
        },
      ]);
    });

    expect(screen.queryByTestId('composer-outbound')).toBeNull();
    expect(screen.queryByTestId('composer-moved-up')).toBeNull();
    expect(screen.queryByTestId('composer-moved-up-show')).toBeNull();
  });
});
