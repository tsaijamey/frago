import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import type { WorkbenchRecord } from '@/hooks/useWorkbenchRecords';
import i18n from '@/i18n';
import {
  CITE_DRAWER_MAX_PCT,
  CITE_DRAWER_MIN_PCT,
  CITE_DRAWER_WIDTH_STORAGE_KEY,
  computeResizedCiteDrawerPct,
  readStoredCiteDrawerWidthPct,
  writeStoredCiteDrawerWidthPct,
} from '../SessionWorkbenchPage';

const getSessionFileContent = vi.fn();
const getSessionFileDiff = vi.fn();
const putSessionFileContent = vi.fn();
const getSessionFileAnnotations = vi.fn();
const putSessionFileAnnotations = vi.fn();
const probeSessionPath = vi.fn();
const listDirectory = vi.fn();

vi.mock('@/api', () => ({
  getSessionFileContent: (sid: string, path: string, scope?: 'touched' | 'cited') =>
    getSessionFileContent(sid, path, scope),
  getSessionFileDiff: (sid: string, path: string) => getSessionFileDiff(sid, path),
  putSessionFileContent: (sid: string, path: string, text: string) =>
    putSessionFileContent(sid, path, text),
  getSessionFileAnnotations: (sid: string) => getSessionFileAnnotations(sid),
  putSessionFileAnnotations: (sid: string, body: unknown) => putSessionFileAnnotations(sid, body),
  probeSessionPath: (sid: string, path: string) => probeSessionPath(sid, path),
  listDirectory: (path: string) => listDirectory(path),
}));

import CiteDrawer, { type CiteDrawerTarget } from '../CiteDrawer';
import RecordStream from '../RecordStream';

beforeAll(async () => {
  await i18n.changeLanguage('zh');
});

const SID = '00a02979-7eb4-5c70-94ae-867c8281e3f6';
const MD_PATH = '/Users/frago/.frago/data/frago-dev/20261210-doc-preview-layout-align/01-rca.md';

function makeMdLinkRecords(): WorkbenchRecord[] {
  return [
    {
      session_id: SID,
      group_id: null,
      id: 'r-md-1',
      seq: 0,
      ts: 1_753_800_000_000,
      kind: 'agent.say',
      agent_path: [],
      payload: {
        text: `详见根因报告 [01-rca.md](file://${MD_PATH})。`,
      },
      raw_available: true,
    },
  ];
}

describe('CiteDrawer 分栏宽度计算与 localStorage 持久化', () => {
  beforeEach(() => {
    window.localStorage.clear();
  });

  afterEach(() => {
    window.localStorage.clear();
  });

  it('拖拽宽度受 32%–64%、最小抽屉 380px 与左列最小 400px 三重约束', () => {
    // 宽屏 1600px：拖到 50%
    expect(computeResizedCiteDrawerPct({ right: 1600, width: 1600 }, 800)).toBe(50);
    // 过窄夹到下限 32%
    expect(computeResizedCiteDrawerPct({ right: 1600, width: 1600 }, 1500)).toBe(
      CITE_DRAWER_MIN_PCT
    );
    // 过宽夹到上限 64%
    expect(computeResizedCiteDrawerPct({ right: 1600, width: 1600 }, 100)).toBe(
      CITE_DRAWER_MAX_PCT
    );
    // 中宽屏 1050px：左列至少留 400px，右侧最多 650px (61.9%)，不会突破左列保底
    expect(computeResizedCiteDrawerPct({ right: 1050, width: 1050 }, 50)).toBe(61.9);
    // 极小宽度 0 返回 null
    expect(computeResizedCiteDrawerPct({ right: 0, width: 0 }, 0)).toBeNull();
  });

  it('localStorage 读写校验合法范围，非法或越界值回退 null', () => {
    expect(readStoredCiteDrawerWidthPct()).toBeNull();
    writeStoredCiteDrawerWidthPct(58);
    expect(window.localStorage.getItem(CITE_DRAWER_WIDTH_STORAGE_KEY)).toBe('58');
    expect(readStoredCiteDrawerWidthPct()).toBe(58);

    window.localStorage.setItem(CITE_DRAWER_WIDTH_STORAGE_KEY, '12');
    expect(readStoredCiteDrawerWidthPct()).toBeNull();

    window.localStorage.setItem(CITE_DRAWER_WIDTH_STORAGE_KEY, 'not-a-number');
    expect(readStoredCiteDrawerWidthPct()).toBeNull();

    writeStoredCiteDrawerWidthPct(null);
    expect(window.localStorage.getItem(CITE_DRAWER_WIDTH_STORAGE_KEY)).toBeNull();
  });
});

describe('CiteDrawer 顶栏加宽/标准切换与受控外部托管模式', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    getSessionFileContent.mockResolvedValue({
      path: MD_PATH,
      size: 128,
      text: '# 标题\n\n正文段落。',
      reason: null,
    });
    getSessionFileAnnotations.mockResolvedValue({ annotations: [] });
  });

  it('渲染加宽/标准一键切换按钮、--cite-drawer-w 变量与 Markdown 居中阅读列 .cite-md-doc', async () => {
    const onToggleWide = vi.fn();
    const { rerender } = render(
      <CiteDrawer
        sessionId={SID}
        target={{ mode: 'file', path: MD_PATH }}
        widthPct={null}
        isWide={false}
        onToggleWide={onToggleWide}
        onClose={() => {}}
        onReveal={() => {}}
        onOpenFullViewer={() => {}}
      />
    );

    const drawer = screen.getByTestId('cite-preview-drawer');
    expect(drawer.style.getPropertyValue('--cite-drawer-w')).toBe('');

    const toggleBtn = screen.getByTestId('cite-width-toggle');
    expect(toggleBtn.textContent).toBe('加宽');
    expect(toggleBtn.classList.contains('is-active')).toBe(false);
    fireEvent.click(toggleBtn);
    expect(onToggleWide).toHaveBeenCalledTimes(1);

    rerender(
      <CiteDrawer
        sessionId={SID}
        target={{ mode: 'file', path: MD_PATH }}
        widthPct={58}
        isWide
        onToggleWide={onToggleWide}
        onClose={() => {}}
        onReveal={() => {}}
        onOpenFullViewer={() => {}}
      />
    );

    expect(drawer.style.getPropertyValue('--cite-drawer-w')).toBe('58%');
    expect(screen.getByTestId('cite-width-toggle').textContent).toBe('标准');
    expect(screen.getByTestId('cite-width-toggle').classList.contains('is-active')).toBe(true);

    const mdPreview = await screen.findByTestId('cite-drawer-md-preview');
    expect(mdPreview.classList.contains('cite-md-doc')).toBe(true);
  });

  it('RecordStream 在 externalCiteDrawer 托管模式下只上报目标、不在内部重复渲染侧栏，并响应 citePeekRequest 弹窗', async () => {
    let drawerState: CiteDrawerTarget | null = null;
    const onCiteDrawerChange = vi.fn((next: CiteDrawerTarget | null) => {
      drawerState = next;
    });
    const onStreamViewChange = vi.fn();

    const { rerender } = render(
      <RecordStream
        sessionId={SID}
        records={makeMdLinkRecords()}
        loading={false}
        loadingOlder={false}
        hasOlder={false}
        error={null}
        onLoadOlder={() => {}}
        minimap
        marks={[
          {
            id: 'm1',
            kind: 'stack',
            record_id: 'r-md-1',
            text: '详见根因报告',
            before: '',
            after: '',
            used: false,
            created_at: '2026-12-10T08:00:00Z',
          } as never,
        ]}
        citeDrawer={drawerState}
        onCiteDrawerChange={onCiteDrawerChange}
        externalCiteDrawer
        onStreamViewChange={onStreamViewChange}
      />
    );

    // 初始未展开预览时，存在未用 stack mark 则 hasStackGutter=true
    expect(onStreamViewChange).toHaveBeenLastCalledWith(
      expect.objectContaining({ hasStackGutter: true })
    );

    // 点击本地 .md 链接，通知外层打开 CiteDrawer，但 RecordStream 内部不重复渲染侧栏
    fireEvent.click(screen.getByRole('link', { name: '01-rca.md' }));
    expect(onCiteDrawerChange).toHaveBeenCalledWith({
      mode: 'file',
      path: MD_PATH,
      line: undefined,
    });
    expect(screen.queryByTestId('cite-preview-drawer')).toBeNull();

    // 外层将 citeDrawer 传回后，自动收起外置暂存文字轨避免挤压左侧对话列
    rerender(
      <RecordStream
        sessionId={SID}
        records={makeMdLinkRecords()}
        loading={false}
        loadingOlder={false}
        hasOlder={false}
        error={null}
        onLoadOlder={() => {}}
        minimap
        marks={[
          {
            id: 'm1',
            kind: 'stack',
            record_id: 'r-md-1',
            text: '详见根因报告',
            before: '',
            after: '',
            used: false,
            created_at: '2026-12-10T08:00:00Z',
          } as never,
        ]}
        citeDrawer={drawerState}
        onCiteDrawerChange={onCiteDrawerChange}
        externalCiteDrawer
        onStreamViewChange={onStreamViewChange}
      />
    );

    await waitFor(() => {
      expect(onStreamViewChange).toHaveBeenLastCalledWith(
        expect.objectContaining({ hasStackGutter: false })
      );
    });

    // 外层点击「弹窗打开」后，通过 citePeekRequest 触发 FileViewer
    rerender(
      <RecordStream
        sessionId={SID}
        records={makeMdLinkRecords()}
        loading={false}
        loadingOlder={false}
        hasOlder={false}
        error={null}
        onLoadOlder={() => {}}
        citeDrawer={null}
        onCiteDrawerChange={onCiteDrawerChange}
        externalCiteDrawer
        citePeekRequest={{ path: MD_PATH, scope: 'cited', at: 1 }}
      />
    );

    expect(await screen.findByTestId('file-viewer')).toBeTruthy();

    // 切换到其他会话时，原有文件预览弹窗必须自动关闭，不得串入新会话
    rerender(
      <RecordStream
        sessionId="sid-other-session"
        records={[]}
        loading={false}
        loadingOlder={false}
        hasOlder={false}
        error={null}
        onLoadOlder={() => {}}
        citeDrawer={null}
        onCiteDrawerChange={onCiteDrawerChange}
        externalCiteDrawer
        citePeekRequest={null}
      />
    );

    await waitFor(() => {
      expect(screen.queryByTestId('file-viewer')).toBeNull();
    });
  });

  it('新建会话尚未拿到 sessionId 时，即使存在残留 citePeekRequest 也绝不弹出 FileViewer', async () => {
    render(
      <RecordStream
        sessionId={null}
        records={[]}
        loading={false}
        loadingOlder={false}
        hasOlder={false}
        error={null}
        onLoadOlder={() => {}}
        citeDrawer={null}
        onCiteDrawerChange={() => {}}
        externalCiteDrawer
        citePeekRequest={{ path: MD_PATH, line: 'L17-L21', scope: 'cited', at: 9 }}
      />
    );

    await waitFor(() => {
      expect(screen.queryByTestId('file-viewer')).toBeNull();
    });
    expect(getSessionFileContent).not.toHaveBeenCalled();
    expect(getSessionFileAnnotations).not.toHaveBeenCalled();
  });
});
