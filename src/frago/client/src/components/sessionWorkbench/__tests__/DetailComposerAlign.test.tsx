/**
 * 方案 5A：会话详情页与输入区单一水平对齐轨道回归测试。
 *
 * 覆盖：
 * 1. `computeDetailTrack` 三断点与主栏实测宽度 `W` 判定（宽屏外置 / 中宽屏同步缩齐 / 窄屏退化）；
 * 2. `SessionWorkbenchPage` 主栏 `ResizeObserver` 动态感应 `W` 变化并写入 `--detail-gutter-l` / `--detail-gutter-r`；
 * 3. `RecordStream` 实测 `#record-stream-scroll` 常驻滚动条占用 `offsetWidth - clientWidth` 并同步 `--stream-sbw`；
 * 4. Watcher 视图与常规流共享 `.wb-stream-scroll` 轨道、`.wwrap` 不再自设水平 `20px`/`14px` 内边距；
 * 5. `Composer` 外壳（floating vs embedded）轨道类名切换，以及窄屏（<=1024px）`composer-stack-pill` 稳定显示与浮层唤醒。
 */

import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import SessionWorkbenchPage, { computeDetailTrack } from '../SessionWorkbenchPage';
import RecordStream from '../RecordStream';
import Composer from '../Composer';
import type { WorkbenchSession } from '@/hooks/useWorkbenchSessions';
import type { WorkbenchRecord } from '@/hooks/useWorkbenchRecords';
import type { WorkbenchMark } from '@/hooks/useSessionMarks';
import { usePageStore } from '@/stores/pageStore';
import i18n from '@/i18n';

beforeAll(async () => {
  await i18n.changeLanguage('zh');
});

const SID = '11111111-1111-4111-8111-111111111111';
const NOW = Date.now();

const state = vi.hoisted(() => ({
  sessions: [] as WorkbenchSession[],
  records: {} as Record<string, WorkbenchRecord[]>,
  marks: [] as WorkbenchMark[],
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
      reload: async () => {},
    }),
  };
});

vi.mock('@/hooks/useWorkbenchRecords', async (importOriginal) => ({
  ...(await importOriginal<Record<string, unknown>>()),
  useWorkbenchRecords: (sid: string | null) => ({
    records: (sid && state.records[sid]) || [],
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
  useSessionLaunch: () => ({ launch: null, begin: () => {}, dismiss: () => {} }),
}));

vi.mock('@/api', async (importOriginal) => ({
  ...(await importOriginal<Record<string, unknown>>()),
  getTmuxWaiting: async () => ({ sessions: [] }),
  getSessionMarks: async () => ({ version: 1, marks: state.marks }),
  putSessionMarks: async (_sid: string, body: unknown) => body,
}));

function makeSession(id: string): WorkbenchSession {
  return {
    session_id: id,
    family: 'claude-code',
    title: 'Align 5A test session',
    directory: '/Users/frago/Repos/frago',
    created_at: NOW - 3_600_000,
    last_active_at: NOW - 60_000,
    last_reply_at: NOW - 60_000,
    agent_paths: [],
    status: 'done',
    digest_done: null,
    digest_stuck: null,
    origin: 'human',
    parent_session_id: null,
  };
}

function makeRecords(sid: string): WorkbenchRecord[] {
  return [
    {
      id: 'rec-u1',
      session_id: sid,
      group_id: null,
      seq: 1,
      ts: NOW - 30_000,
      agent_path: [],
      kind: 'user.say',
      payload: { text: '请对齐详情流与输入区' },
      raw_available: false,
    },
    {
      id: 'rec-a1',
      session_id: sid,
      group_id: 'g1',
      seq: 2,
      ts: NOW - 20_000,
      agent_path: [],
      kind: 'agent.say',
      payload: { text: '收到，采用方案 5A 处理三断点与常驻滚动条。' },
      raw_available: false,
    },
    {
      id: 'rec-h1',
      session_id: sid,
      group_id: null,
      seq: 3,
      ts: NOW - 10_000,
      agent_path: [],
      kind: 'context.inject',
      payload: { source: 'hook', content: 'hook context' },
      raw_available: false,
    },
  ];
}

function makeStackMark(): WorkbenchMark {
  return {
    id: 'mk-stack-1',
    kind: 'stack',
    record_id: 'rec-a1',
    text: '采用方案 5A',
    occurrence: 0,
    note: '对齐主栏',
    used: false,
    created_at: 1,
    used_at: null,
  };
}

function installViewportMock(width: number) {
  const listeners = new Set<() => void>();
  Object.defineProperty(window, 'innerWidth', {
    configurable: true,
    writable: true,
    value: width,
  });
  const matchMedia = vi.fn().mockImplementation((query: string) => {
    const m = query.match(/max-width:\s*(\d+)px/);
    const maxW = m ? Number(m[1]) : Infinity;
    return {
      matches: window.innerWidth <= maxW,
      media: query,
      onchange: null,
      addEventListener: (_evt: string, cb: () => void) => listeners.add(cb),
      removeEventListener: (_evt: string, cb: () => void) => listeners.delete(cb),
      addListener: (cb: () => void) => listeners.add(cb),
      removeListener: (cb: () => void) => listeners.delete(cb),
      dispatchEvent: () => true,
    };
  });
  vi.stubGlobal('matchMedia', matchMedia);
  return {
    setWidth(nextW: number) {
      window.innerWidth = nextW;
      listeners.forEach((cb) => cb());
      window.dispatchEvent(new Event('resize'));
    },
  };
}

class MockResizeObserver {
  static instances: MockResizeObserver[] = [];
  cb: ResizeObserverCallback;
  targets = new Set<Element>();
  constructor(cb: ResizeObserverCallback) {
    this.cb = cb;
    MockResizeObserver.instances.push(this);
  }
  observe(el: Element) {
    this.targets.add(el);
  }
  unobserve(el: Element) {
    this.targets.delete(el);
  }
  disconnect() {
    this.targets.clear();
  }
  static triggerAll() {
    for (const inst of MockResizeObserver.instances) {
      const entries = Array.from(inst.targets).map(
        (target) =>
          ({
            target,
            contentRect: {
              width: (target as HTMLElement).clientWidth || 0,
              height: (target as HTMLElement).clientHeight || 0,
              top: 0,
              left: 0,
              bottom: (target as HTMLElement).clientHeight || 0,
              right: (target as HTMLElement).clientWidth || 0,
              x: 0,
              y: 0,
              toJSON: () => ({}),
            },
          }) as unknown as ResizeObserverEntry
      );
      if (entries.length > 0) {
        inst.cb(entries, inst as unknown as ResizeObserver);
      }
    }
  }
}

describe('方案 5A · 三断点轨道计算 computeDetailTrack', () => {
  it('宽屏（>=1280 且主栏 W >= 1312）：主栏居中不动，左右恒为 20px', () => {
    expect(
      computeDetailTrack({ viewportWidth: 1920, paneWidth: 1392, showMinimap: false, hasStackGutter: false })
    ).toEqual({ tier: 'wide', gutterL: 20, gutterR: 20 });

    expect(
      computeDetailTrack({ viewportWidth: 1920, paneWidth: 1392, showMinimap: true, hasStackGutter: true })
    ).toEqual({ tier: 'wide', gutterL: 20, gutterR: 20 });

    expect(
      computeDetailTrack({ viewportWidth: 1728, paneWidth: 1384, showMinimap: true, hasStackGutter: true })
    ).toEqual({ tier: 'wide', gutterL: 20, gutterR: 20 });

    expect(
      computeDetailTrack({ viewportWidth: 1840, paneWidth: 1312, showMinimap: true, hasStackGutter: true })
    ).toEqual({ tier: 'wide', gutterL: 20, gutterR: 20 });
  });

  it('中宽屏（1025–1279 或 >=1280 但 W < 1312）：同步右让位 144 / 176 / 40 / 20', () => {
    // >=1280 但主栏 W=912 < 1312（1440 展开侧栏）
    expect(
      computeDetailTrack({ viewportWidth: 1440, paneWidth: 912, showMinimap: true, hasStackGutter: true })
    ).toEqual({ tier: 'medium-wide', gutterL: 20, gutterR: 176 });

    expect(
      computeDetailTrack({ viewportWidth: 1440, paneWidth: 912, showMinimap: true, hasStackGutter: false })
    ).toEqual({ tier: 'medium-wide', gutterL: 20, gutterR: 40 });

    // 1440 折叠侧栏 W=1096 >= 1040 且无 Stack 时右侧留白 >= 40px，同步 20px 不挤压
    expect(
      computeDetailTrack({ viewportWidth: 1440, paneWidth: 1096, showMinimap: true, hasStackGutter: false })
    ).toEqual({ tier: 'medium-wide', gutterL: 20, gutterR: 20 });

    // W=1039 与 W=1040 临界判定
    expect(
      computeDetailTrack({ viewportWidth: 1440, paneWidth: 1039, showMinimap: true, hasStackGutter: false })
    ).toEqual({ tier: 'medium-wide', gutterL: 20, gutterR: 40 });
    expect(
      computeDetailTrack({ viewportWidth: 1440, paneWidth: 1040, showMinimap: true, hasStackGutter: false })
    ).toEqual({ tier: 'medium-wide', gutterL: 20, gutterR: 20 });

    // 1025–1279 紧凑桌面（1180）
    expect(
      computeDetailTrack({ viewportWidth: 1180, paneWidth: 652, showMinimap: true, hasStackGutter: true })
    ).toEqual({ tier: 'medium-wide', gutterL: 20, gutterR: 144 });

    expect(
      computeDetailTrack({ viewportWidth: 1180, paneWidth: 652, showMinimap: false, hasStackGutter: false })
    ).toEqual({ tier: 'medium-wide', gutterL: 20, gutterR: 20 });
  });

  it('窄屏（<=1024px）：平板 20px / 手机 14px，有缩略轨同步 40px', () => {
    expect(
      computeDetailTrack({ viewportWidth: 1024, paneWidth: 736, showMinimap: true, hasStackGutter: true })
    ).toEqual({ tier: 'narrow', gutterL: 20, gutterR: 40 });

    expect(
      computeDetailTrack({ viewportWidth: 1024, paneWidth: 736, showMinimap: false, hasStackGutter: false })
    ).toEqual({ tier: 'narrow', gutterL: 20, gutterR: 20 });

    expect(
      computeDetailTrack({ viewportWidth: 390, paneWidth: 390, showMinimap: true, hasStackGutter: true })
    ).toEqual({ tier: 'narrow', gutterL: 14, gutterR: 40 });

    expect(
      computeDetailTrack({ viewportWidth: 390, paneWidth: 390, showMinimap: false, hasStackGutter: false })
    ).toEqual({ tier: 'narrow', gutterL: 14, gutterR: 14 });
  });
});

describe('方案 5A · 页面轨道、Watcher 盒模型、--stream-sbw 与窄屏胶囊 DOM 回归', () => {
  const originalResizeObserver = globalThis.ResizeObserver;

  beforeEach(() => {
    MockResizeObserver.instances = [];
    vi.stubGlobal('ResizeObserver', MockResizeObserver);
    state.sessions = [makeSession(SID)];
    state.records = { [SID]: makeRecords(SID) };
    state.marks = [makeStackMark()];
    usePageStore.setState({ workbenchSessionId: SID });
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => ({ ok: true, json: async () => ({ viewed: {} }) }))
    );
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    if (originalResizeObserver) {
      globalThis.ResizeObserver = originalResizeObserver;
    }
  });

  it('主栏 ResizeObserver 动态响应 W 变化，同步更新 --detail-gutter-l/r 与 --stream-sbw', async () => {
    const vp = installViewportMock(1920);
    render(<SessionWorkbenchPage />);

    const mainPane = await screen.findByTestId('detail-main-pane');
    const scroller = await screen.findByTestId('record-stream-scroll');
    const composer = await screen.findByTestId('composer');

    // Composer floating 外壳采用 wb-composer-floating 与 wb-composer-inner
    expect(composer.className).toContain('wb-composer-floating');
    expect(composer.className).not.toContain('px-5');
    expect(composer.querySelector('.wb-composer-inner')).toBeTruthy();

    // 模拟宽屏主栏 W = 1392
    Object.defineProperty(mainPane, 'clientWidth', { configurable: true, value: 1392 });
    Object.defineProperty(scroller, 'offsetWidth', { configurable: true, value: 1392 });
    Object.defineProperty(scroller, 'clientWidth', { configurable: true, value: 1392 });
    await act(async () => {
      MockResizeObserver.triggerAll();
    });

    await waitFor(() => {
      expect(mainPane.getAttribute('data-detail-tier')).toBe('wide');
      expect(mainPane.style.getPropertyValue('--detail-gutter-l')).toBe('20px');
      expect(mainPane.style.getPropertyValue('--detail-gutter-r')).toBe('20px');
      expect(mainPane.style.getPropertyValue('--stream-sbw')).toBe('0px');
    });

    // 切换到 1440×900 侧栏展开（W = 912 < 1312），有未消费 Stack 时同步缩齐 176px
    Object.defineProperty(mainPane, 'clientWidth', { configurable: true, value: 912 });
    Object.defineProperty(scroller, 'offsetWidth', { configurable: true, value: 912 });
    Object.defineProperty(scroller, 'clientWidth', { configurable: true, value: 912 });
    await act(async () => {
      vp.setWidth(1440);
      MockResizeObserver.triggerAll();
    });

    await waitFor(() => {
      expect(mainPane.getAttribute('data-detail-tier')).toBe('medium-wide');
      expect(mainPane.style.getPropertyValue('--detail-gutter-r')).toBe('176px');
    });

    // 切换到 Hooks 镜头（无 Minimap，模拟常驻 17px 滚动条）
    Object.defineProperty(scroller, 'offsetWidth', { configurable: true, value: 912 });
    Object.defineProperty(scroller, 'clientWidth', { configurable: true, value: 895 });
    const inspectToggle = await screen.findByTestId('lens-inspect-toggle');
    await act(async () => {
      fireEvent.click(inspectToggle);
    });
    const hookBtn = await screen.findByTestId('lens-hook');
    await act(async () => {
      fireEvent.click(hookBtn);
      MockResizeObserver.triggerAll();
    });

    await waitFor(() => {
      expect(mainPane.style.getPropertyValue('--detail-gutter-r')).toBe('20px');
      expect(mainPane.style.getPropertyValue('--stream-sbw')).toBe('17px');
    });

    // 切回 1024px 窄屏：激活 composer-stack-pill 且点击可打开 StackPopover
    await act(async () => {
      vp.setWidth(1024);
      MockResizeObserver.triggerAll();
    });
    const pill = await screen.findByTestId('composer-stack-pill');
    expect(pill).toBeTruthy();
    await act(async () => {
      fireEvent.click(pill);
    });
    expect(await screen.findByTestId('stack-popover')).toBeTruthy();
  });

  it('Watcher 视图下 #record-stream-scroll 仍挂载 wb-stream-scroll，且移除独立水平 padding 差异', () => {
    render(
      <RecordStream
        sessionId={SID}
        records={makeRecords(SID)}
        loading={false}
        loadingOlder={false}
        hasOlder={false}
        error={null}
        onLoadOlder={async () => {}}
        marks={[makeStackMark()]}
        minimap
      />
    );

    const scroller = screen.getByTestId('record-stream-scroll');
    expect(scroller.className).toContain('wb-stream-scroll');
    expect(scroller.className).toContain('has-stack-gutter');

    // 切换到 Watcher
    fireEvent.click(screen.getByTestId('lens-watcher'));
    expect(screen.getByTestId('watcher-view')).toBeTruthy();
    expect(scroller.className).toContain('wb-stream-scroll');
    expect(scroller.className).not.toContain('pb-10');
    expect(scroller.className).not.toContain('has-stack-gutter');
    expect(scroller.className).not.toContain('record-stream-no-bar');
  });

  it('Composer embedded 布局保持 px-3.5 py-2.5，不被 floating 轨道类污染且隐藏顶边悬浮吉祥物', () => {
    render(<Composer sessionId={SID} family="claude-code" layout="embedded" onSent={() => {}} />);
    const composer = screen.getByTestId('composer');
    expect(composer.getAttribute('data-layout')).toBe('embedded');
    expect(composer.className).toContain('px-3.5 py-2.5');
    expect(composer.className).not.toContain('wb-composer-floating');
    expect(screen.queryByTestId('composer-walker')).toBeNull();
  });

  it('workbench.css 契约：.wwrap 无水平 padding，--stream-sbw 仅加在 Composer 侧', async () => {
    const fsMod = (await import(/* @vite-ignore */ ['node', 'fs'].join(':'))) as {
      readFileSync: (path: string, encoding: string) => string;
    };
    const pathMod = (await import(/* @vite-ignore */ ['node', 'path'].join(':'))) as {
      resolve: (...segments: string[]) => string;
    };
    const proc = (globalThis as unknown as { process: { cwd: () => string } }).process;
    const workbenchCss = fsMod.readFileSync(
      pathMod.resolve(proc.cwd(), 'src/styles/pages/workbench.css'),
      'utf8'
    );
    expect(workbenchCss).toContain('padding: 18px 0 34px;');
    expect(workbenchCss).toContain('padding: 14px 0 28px;');
    expect(workbenchCss).toContain('padding-right: calc(var(--detail-gutter-r, 20px) + var(--stream-sbw, 0px));');
    expect(workbenchCss).toContain('.stream-jump.has-minimap');
  });
});
