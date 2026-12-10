/**
 * 点开一份文件那个浮窗。
 *
 * 盯五件事：内容照实摆（过大、读不成文本、取不到各说各的，NEVER 拿半份当整份）、
 * Esc 关与 ‹ › 翻这一套键在位（铺满视口时 Esc 先退铺满再关窗）、「打开所在目录」把路径原样交给外面、
 * 左边那一列点一下就翻、染色回来之后确实换成了染过的 HTML。
 */

import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';

const getSessionFileContent = vi.fn();
const getSessionFileDiff = vi.fn();
const putSessionFileContent = vi.fn();
const getSessionFileAnnotations = vi.fn();
const putSessionFileAnnotations = vi.fn();
const probeSessionPath = vi.fn();
const listDirectory = vi.fn();
vi.mock('@/api', () => ({
  getSessionFileContent: (sid: string, path: string, scope?: 'touched' | 'cited') =>
    scope !== undefined ? getSessionFileContent(sid, path, scope) : getSessionFileContent(sid, path),
  getSessionFileDiff: (sid: string, path: string) => getSessionFileDiff(sid, path),
  putSessionFileContent: (sid: string, path: string, text: string) =>
    putSessionFileContent(sid, path, text),
  getSessionFileAnnotations: (sid: string) => getSessionFileAnnotations(sid),
  putSessionFileAnnotations: (sid: string, body: unknown) => putSessionFileAnnotations(sid, body),
  probeSessionPath: (sid: string, path: string) => probeSessionPath(sid, path),
  listDirectory: (path: string) => listDirectory(path),
}));

const loadHighlighter = vi.fn();
vi.mock('@/utils/codeHighlight', () => ({
  loadHighlighter: () => loadHighlighter(),
  MAX_HIGHLIGHT_CHARS: 200_000,
  MAX_AUTODETECT_CHARS: 40_000,
}));

import FileViewer, { resolvePreviewSelectionLines } from '../FileViewer';
import type { SessionFileRow } from '@/types/api';
import { useFilePins } from '@/stores/filePins';
import i18n from '@/i18n';

beforeAll(async () => {
  await i18n.changeLanguage('zh');
});

const FILES: SessionFileRow[] = [
  { path: '/w/src/a.py', action: 'created', count: 1, first_seq: 0 },
  { path: '/w/src/b.py', action: 'modified', count: 3, first_seq: 4 },
];

/** 引擎取不回来那一档：染色无限期在路上，内容按纯文本摆。 */
function neverHighlight() {
  loadHighlighter.mockReturnValue(new Promise(() => {}));
}

beforeEach(() => {
  localStorage.removeItem('file-browser-pins');
  useFilePins.setState({ pins: [], activePath: null, pendingTarget: null });
  getSessionFileContent.mockReset();
  getSessionFileDiff.mockReset();
  putSessionFileContent.mockReset();
  getSessionFileAnnotations.mockReset();
  putSessionFileAnnotations.mockReset();
  probeSessionPath.mockReset();
  listDirectory.mockReset();
  loadHighlighter.mockReset();
  listDirectory.mockResolvedValue({ path: '/w', entries: [] });
  neverHighlight();
  probeSessionPath.mockResolvedValue({
    path: '/w/src/a.py',
    resolved: '/w/src/a.py',
    exists: true,
    is_file: true,
    size: 12,
  });
  getSessionFileAnnotations.mockResolvedValue({
    version: 1,
    trace_path: '~/.frago/sessions/claude-code/sid-1/file-annotations.json',
    annotations: [],
  });
  putSessionFileAnnotations.mockImplementation(async (_sid: string, body: unknown) => ({
    ...(body as object),
    trace_path: '~/.frago/sessions/claude-code/sid-1/file-annotations.json',
  }));
  getSessionFileContent.mockResolvedValue({
    path: '/w/src/a.py',
    size: 12,
    text: 'x = 1\ny = 2\n',
    reason: null,
  });
  getSessionFileDiff.mockResolvedValue({
    path: '/w/src/a.py',
    size: 12,
    reason: null,
    before: null,
    source: 'git HEAD',
    rows: [
      [{ sign: '-', no: 1, text: 'x = 1' }, { sign: '+', no: 1, text: 'x = 2' }],
      [{ sign: ' ', no: 2, text: 'y = 2' }, { sign: ' ', no: 2, text: 'y = 2' }],
    ],
  });
});

function open(overrides: Partial<Parameters<typeof FileViewer>[0]> = {}) {
  const props = {
    sessionId: 'sid-1',
    files: FILES,
    index: 0,
    onClose: vi.fn(),
    onStep: vi.fn(),
    onReveal: vi.fn(),
    ...overrides,
  };
  render(<FileViewer {...props} />);
  return props;
}

describe('内容摆出来', () => {
  it('取回来的正文照原样摆，路径与「新建／改过」写在头上', async () => {
    open();

    await waitFor(() => expect(screen.getByText(/x = 1/)).toBeTruthy());
    expect(getSessionFileContent).toHaveBeenCalledWith('sid-1', '/w/src/a.py');
    expect(screen.getByTestId('file-viewer').textContent).toContain('a.py');
    expect(screen.getByTestId('file-viewer').textContent).toContain('新建');
  });

  it('染色回来之后换成染过的 HTML', async () => {
    loadHighlighter.mockResolvedValue({
      getLanguage: () => true,
      highlight: () => ({ value: '<span class="hljs-keyword">def</span> f():' }),
      highlightAuto: () => ({ value: 'auto' }),
    });
    getSessionFileContent.mockResolvedValue({
      path: '/w/src/a.py',
      size: 12,
      text: 'def f():',
      reason: null,
    });

    open();

    await waitFor(() => expect(document.querySelector('.hljs-keyword')).toBeTruthy());
    expect(document.querySelector('.hljs-keyword')?.textContent).toBe('def');
  });

  it('太大：说有多大、去哪儿开，不摆半份', async () => {
    getSessionFileContent.mockResolvedValue({
      path: '/w/src/a.py',
      size: 2 * 1024 * 1024,
      text: null,
      reason: 'too-large',
    });

    open();

    await waitFor(() => expect(screen.getByText(/2\.0 MB/)).toBeTruthy());
    expect(screen.getByTestId('file-viewer').textContent).toContain('太大');
    expect(document.querySelector('pre')).toBeNull();
  });

  it('读不成文本：照实说它是二进制的', async () => {
    getSessionFileContent.mockResolvedValue({
      path: '/w/src/a.py',
      size: 8,
      text: null,
      reason: 'not-text',
    });

    open();

    await waitFor(() => expect(screen.getByText(/读不成文本/)).toBeTruthy());
  });

  it('无权限或不可读：照实渲染不可读提示，不混成二进制提示', async () => {
    getSessionFileContent.mockResolvedValue({
      path: '/w/src/a.py',
      size: 12,
      text: null,
      reason: 'unreadable',
    });

    open();

    await waitFor(() => expect(screen.getByText(/没有读这份文件的权限/)).toBeTruthy());
    expect(screen.getByTestId('file-viewer').textContent).not.toContain('读不成文本');
  });

  it('图片文件（如 .png）直接内联渲染图片预览，不当文本去读也不报二进制错误', () => {
    const pngPath =
      '/Users/frago/.frago/data/frago-promotion/20261031-upwork-profile-v2/portfolio/portfolio-1-quant-dashboard.png';
    open({
      files: [{ path: pngPath, action: 'modified', count: 1, first_seq: 0 }],
      index: 0,
    });

    const img = screen.getByTestId('file-viewer-image-preview') as HTMLImageElement;
    expect(img).toBeTruthy();
    expect(img.getAttribute('src')).toContain(encodeURIComponent(pngPath));
    expect(getSessionFileContent).not.toHaveBeenCalled();
  });

  it('取不到：把服务端说的话摆出来，不摆一个空白窗口', async () => {
    getSessionFileContent.mockRejectedValue(new Error('File is gone: /w/src/a.py'));

    open();

    await waitFor(() => expect(screen.getByText(/File is gone/)).toBeTruthy());
    expect(screen.getByTestId('file-viewer').textContent).toContain('没取到');
  });
});

describe('翻页与那几个动作', () => {
  it('‹ › 与左右键各走一步，方向不反', () => {
    const { onStep } = open();

    fireEvent.click(screen.getByTestId('file-viewer-next'));
    expect(onStep).toHaveBeenLastCalledWith(1);
    fireEvent.click(screen.getByTestId('file-viewer-prev'));
    expect(onStep).toHaveBeenLastCalledWith(-1);

    fireEvent.keyDown(document, { key: 'ArrowLeft' });
    expect(onStep).toHaveBeenLastCalledWith(-1);
    fireEvent.keyDown(document, { key: 'ArrowRight' });
    expect(onStep).toHaveBeenLastCalledWith(1);
  });

  it('Esc 关掉，点窗外也关掉', () => {
    const { onClose } = open();

    fireEvent.keyDown(document, { key: 'Escape' });
    expect(onClose).toHaveBeenCalledTimes(1);
    fireEvent.click(screen.getByTestId('file-viewer-backdrop'));
    expect(onClose).toHaveBeenCalledTimes(2);
  });

  it('铺满视口：点一下铺满，再点还原；Esc 逐层退，不一口气关窗', () => {
    const { onClose } = open();
    const win = screen.getByTestId('file-viewer-window');

    // 默认是固定比例窗口，没有铺满。
    expect(win.className).not.toContain('w-full');
    expect(screen.getByTestId('file-viewer-maximize').getAttribute('aria-pressed')).toBe('false');

    // 点铺满：窗口换成占满整屏的那套尺寸。
    fireEvent.click(screen.getByTestId('file-viewer-maximize'));
    expect(win.className).toContain('w-full');
    expect(screen.getByTestId('file-viewer-maximize').getAttribute('aria-pressed')).toBe('true');

    // 全屏时 Esc 先退全屏，浮窗还在。
    fireEvent.keyDown(document, { key: 'Escape' });
    expect(win.className).not.toContain('w-full');
    expect(onClose).not.toHaveBeenCalled();

    // 退出全屏后再按 Esc 才关窗。
    fireEvent.keyDown(document, { key: 'Escape' });
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it('左边那一列点一下就是翻到那一份', () => {
    const { onStep } = open();

    fireEvent.click(screen.getByTitle('/w/src/b.py'));
    // 当前在第一份，点第二份就是往后一步。
    expect(onStep).toHaveBeenCalledWith(1);
  });

  it('「打开所在目录」把这一份的路径原样交出去', () => {
    const { onReveal } = open();

    fireEvent.click(screen.getByTestId('file-viewer-reveal'));
    expect(onReveal).toHaveBeenCalledWith('/w/src/a.py');
  });

  it('「复制完整路径」把路径写进剪贴板', async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, 'clipboard', {
      value: { writeText },
      configurable: true,
    });

    open();
    fireEvent.click(screen.getByTestId('file-viewer-copy'));

    await waitFor(() => expect(writeText).toHaveBeenCalledWith('/w/src/a.py'));
  });
});

describe('内容 / 改动 那一档', () => {
  it('读得出内容才有这一档：读不出来的（太大）连内容都没有，没什么可对照的', async () => {
    getSessionFileContent.mockResolvedValue({
      path: '/w/src/a.py',
      size: 2 * 1024 * 1024,
      text: null,
      reason: 'too-large',
    });

    open();

    await waitFor(() => expect(screen.getByText(/2\.0 MB/)).toBeTruthy());
    expect(screen.queryByTestId('file-viewer-mode')).toBeNull();
  });

  it('默认看内容，改动那一档要点过去才取', async () => {
    open();

    await waitFor(() => expect(screen.getByText(/x = 1/)).toBeTruthy());
    expect(screen.getByTestId('file-viewer-mode-file').getAttribute('aria-pressed')).toBe('true');
    // 没点过「改动」就不该去取：那一路要慢一步（服务端还得去 git 里取上一版）。
    expect(getSessionFileDiff).not.toHaveBeenCalled();
  });

  it('切到改动：左右两列对着摆，删的那行一层红底、增的那行一层绿底', async () => {
    open();
    await waitFor(() => expect(screen.getByText(/x = 1/)).toBeTruthy());

    fireEvent.click(screen.getByTestId('file-viewer-mode-changes'));

    await waitFor(() => expect(getSessionFileDiff).toHaveBeenCalledWith('sid-1', '/w/src/a.py'));
    const diff = await screen.findByTestId('file-diff');
    // 左边那一侧的来路说清楚：来自 git HEAD，不是会话开始那一刻的快照。
    expect(diff.textContent).toContain('git HEAD');
    const cells = diff.querySelectorAll('.diff-cell');
    expect([...cells].map((c) => c.getAttribute('data-sign'))).toEqual(['-', '+', ' ', ' ']);
    expect(diff.textContent).toContain('改动之前');
    expect(diff.textContent).toContain('现在');
  });

  it('这场会话新建的：只有右边一列，并写明 git 里没有上一版', async () => {
    getSessionFileDiff.mockResolvedValue({
      path: '/w/src/a.py',
      size: 12,
      reason: null,
      before: 'new',
      source: null,
      rows: [
        [null, { sign: '+', no: 1, text: 'x = 1' }],
        [null, { sign: '+', no: 2, text: 'y = 2' }],
      ],
    });
    open();
    await waitFor(() => expect(screen.getByText(/x = 1/)).toBeTruthy());

    fireEvent.click(screen.getByTestId('file-viewer-mode-changes'));

    const diff = await screen.findByTestId('file-diff');
    expect(diff.textContent).toContain('新建');
    const cells = diff.querySelectorAll('.diff-cell');
    expect([...cells].map((c) => c.getAttribute('data-sign'))).toEqual(['+', '+']);
    // 没有左边那一侧，就不摆「改动之前 / 现在」那行表头。
    expect(diff.textContent).not.toContain('改动之前');
  });

  it('不在 git 仓库里：照实说没有上一版，不装成新建的', async () => {
    getSessionFileDiff.mockResolvedValue({
      path: '/w/src/a.py',
      size: 12,
      reason: null,
      before: 'not-git',
      source: null,
      rows: [[null, { sign: '+', no: 1, text: 'x = 1' }]],
    });
    open();
    await waitFor(() => expect(screen.getByText(/x = 1/)).toBeTruthy());

    fireEvent.click(screen.getByTestId('file-viewer-mode-changes'));

    const diff = await screen.findByTestId('file-diff');
    expect(diff.textContent).toContain('不在 git 仓库里');
  });

  it('与 HEAD 那版没差别：说出来，免得人以为看错了', async () => {
    getSessionFileDiff.mockResolvedValue({
      path: '/w/src/a.py',
      size: 12,
      reason: null,
      before: null,
      source: 'git HEAD',
      rows: [[{ sign: ' ', no: 1, text: 'x = 1' }, { sign: ' ', no: 1, text: 'x = 1' }]],
    });
    open();
    await waitFor(() => expect(screen.getByText(/x = 1/)).toBeTruthy());

    fireEvent.click(screen.getByTestId('file-viewer-mode-changes'));

    await waitFor(() =>
      expect(screen.getByTestId('file-diff-same').textContent).toContain('没有差别')
    );
  });

  it('翻到下一个文件就回到「看内容」那一档', async () => {
    const props = {
      sessionId: 'sid-1',
      files: FILES,
      onClose: vi.fn(),
      onStep: vi.fn(),
      onReveal: vi.fn(),
    };
    const { rerender } = render(<FileViewer {...props} index={0} />);
    await waitFor(() => expect(screen.getByText(/x = 1/)).toBeTruthy());
    fireEvent.click(screen.getByTestId('file-viewer-mode-changes'));
    await screen.findByTestId('file-diff');

    // 翻到第二份：那一档要落回「看内容」——人翻下一份时想看的是它长什么样。
    rerender(<FileViewer {...props} index={1} />);

    await waitFor(() =>
      expect(screen.getByTestId('file-viewer-mode-file').getAttribute('aria-pressed')).toBe('true')
    );
  });
});

describe('换了文件就重取', () => {
  it('第几份变了，问的就是那一份', async () => {
    getSessionFileContent.mockImplementation(async (_sid: string, path: string) => ({
      path,
      size: 1,
      text: `${path}\n`,
      reason: null,
    }));

    const { rerender } = render(
      <FileViewer
        sessionId="sid-1"
        files={FILES}
        index={0}
        onClose={vi.fn()}
        onStep={vi.fn()}
        onReveal={vi.fn()}
      />
    );
    await waitFor(() => expect(getSessionFileContent).toHaveBeenCalledWith('sid-1', '/w/src/a.py'));

    rerender(
      <FileViewer
        sessionId="sid-1"
        files={FILES}
        index={1}
        onClose={vi.fn()}
        onStep={vi.fn()}
        onReveal={vi.fn()}
      />
    );
    await waitFor(() => expect(getSessionFileContent).toHaveBeenCalledWith('sid-1', '/w/src/b.py'));
  });
});

describe('固定比例大窗口、文档批注落盘与打包填入对话框', () => {
  it('默认窗口与主视口呈固定比例 88vw × 86vh，切到改动模式扩展为 92vw × 86vh', async () => {
    open();
    await waitFor(() => expect(screen.getByText(/x = 1/)).toBeTruthy());

    const win = screen.getByTestId('file-viewer-window');
    expect(win.className).toContain('w-[88vw]');
    expect(win.className).toContain('h-[86vh]');

    fireEvent.click(screen.getByTestId('file-viewer-mode-changes'));
    expect(win.className).toContain('w-[92vw]');
  });

  it('点击行号添加批注并关联落盘到当前会话目录，打包后填入对话框并关闭浮窗', async () => {
    const onPackPrompt = vi.fn();
    const { onClose } = open({ onPackPrompt });

    await waitFor(() => expect(screen.getByText(/x = 1/)).toBeTruthy());
    await waitFor(() =>
      expect(screen.getByTestId('file-viewer-trace-path').textContent).toContain(
        '~/.frago/sessions/claude-code/sid-1/file-annotations.json'
      )
    );

    // 点击第 1 行行号按钮打开行内批注框
    fireEvent.click(screen.getByTestId('file-viewer-line-btn-1'));
    const input = screen.getByTestId('file-viewer-inline-input');
    fireEvent.change(input, { target: { value: '把常量提取到配置模块' } });
    fireEvent.click(screen.getByTestId('file-viewer-inline-save'));

    // 行内批注卡片与右侧批注栏同步出现，且向服务端发起 PUT 落盘
    expect(screen.getByTestId('file-viewer-inline-card').textContent).toContain(
      '把常量提取到配置模块'
    );
    expect(screen.getByTestId('file-viewer-annotation-item').textContent).toContain(
      '把常量提取到配置模块'
    );
    await waitFor(() => expect(putSessionFileAnnotations).toHaveBeenCalledTimes(1));

    // 点击打包按钮，组装完整新 prompt 交给 Composer 并关闭浮窗
    fireEvent.click(screen.getByTestId('file-viewer-pack-btn'));
    expect(onPackPrompt).toHaveBeenCalledTimes(1);
    const packed = onPackPrompt.mock.calls[0][0];
    expect(packed.count).toBe(1);
    expect(packed.tracePath).toBe('~/.frago/sessions/claude-code/sid-1/file-annotations.json');
    expect(packed.text).toContain('/w/src/a.py:L1');
    expect(packed.text).toContain('x = 1');
    expect(packed.text).toContain('>>> 把常量提取到配置模块');
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it('打开 .md 文件时默认进入「预览」模式渲染 Markdown，并可切回「内容」查看源码行', async () => {
    const mdFiles: SessionFileRow[] = [
      { path: '/w/docs/design.md', action: 'modified', count: 2, first_seq: 1 },
    ];
    getSessionFileContent.mockResolvedValue({
      path: '/w/docs/design.md',
      size: 42,
      text: '# 架构说明\n\n- 第一条约束\n- 第二条约束\n',
      reason: null,
    });

    open({ files: mdFiles, index: 0 });

    await waitFor(() => expect(screen.getByTestId('file-viewer-md-preview')).toBeTruthy());
    expect(screen.getByTestId('file-viewer-mode-preview').getAttribute('aria-pressed')).toBe(
      'true'
    );
    expect(screen.getByTestId('file-viewer-md-preview').querySelector('h1')?.textContent).toBe(
      '架构说明'
    );
    expect(screen.getByTestId('file-viewer-md-preview').querySelectorAll('li').length).toBe(2);

    // 预览模式下仍可直接点击 + L1 添加批注
    fireEvent.click(screen.getByTestId('file-viewer-quick-annotate'));
    fireEvent.change(screen.getByTestId('file-viewer-inline-input'), {
      target: { value: '补充架构图' },
    });
    fireEvent.click(screen.getByTestId('file-viewer-inline-save'));
    expect(screen.getByTestId('file-viewer-annotation-item').textContent).toContain('补充架构图');

    // 切到「内容」模式查看带行号的源码
    fireEvent.click(screen.getByTestId('file-viewer-mode-file'));
    expect(screen.getByTestId('file-viewer-mode-file').getAttribute('aria-pressed')).toBe('true');
    expect(screen.getAllByTestId('file-viewer-line').length).toBe(4);
  });

  it('打开 .html 文件时默认进入「预览」模式，通过沙箱 iframe 渲染 HTML 文档', async () => {
    const htmlFiles: SessionFileRow[] = [
      { path: '/w/proto/index.html', action: 'created', count: 1, first_seq: 1 },
    ];
    const htmlSource = '<!doctype html><html><body><h1>Prototype Demo</h1></body></html>';
    getSessionFileContent.mockResolvedValue({
      path: '/w/proto/index.html',
      size: htmlSource.length,
      text: htmlSource,
      reason: null,
    });

    open({ files: htmlFiles, index: 0 });

    await waitFor(() => expect(screen.getByTestId('file-viewer-html-preview')).toBeTruthy());
    expect(screen.getByTestId('file-viewer-mode-preview').getAttribute('aria-pressed')).toBe(
      'true'
    );
    const iframe = screen.getByTestId('file-viewer-html-preview') as HTMLIFrameElement;
    expect(iframe.getAttribute('srcdoc')).toBe(htmlSource);

    // HTML 预览 iframe 内按 Esc 同样先退出铺满视口、不直接把浮窗关掉
    fireEvent.load(iframe);
    fireEvent.click(screen.getByTestId('file-viewer-maximize'));
    const win = screen.getByTestId('file-viewer-window');
    expect(win.className).toContain('w-full');
    if (iframe.contentDocument) {
      fireEvent.keyDown(iframe.contentDocument, { key: 'Escape' });
      expect(win.className).not.toContain('w-full');
    }

    // 切到「内容」可查看 HTML 源码行
    fireEvent.click(screen.getByTestId('file-viewer-mode-file'));
    expect(screen.getByTestId('file-viewer-mode-file').getAttribute('aria-pressed')).toBe('true');
    expect(screen.getAllByTestId('file-viewer-line').length).toBe(1);
  });

  it('在 HTML 渲染预览网页内划选跨标签或多行文本，先浮出「批注」选择按钮保留复制选区，点击后才打开输入框并完成批注落盘', async () => {
    const htmlFiles: SessionFileRow[] = [
      { path: '/w/proto/poster.html', action: 'created', count: 1, first_seq: 1 },
    ];
    const htmlSource = [
      '<!doctype html>',
      '<html>',
      '<head>',
      '<style>.em-gold { color: #fbbf24; }</style>',
      '</head>',
      '<body>',
      '  <div class="section">',
      '    <span class="section-index">01</span>',
      '    <h2 class="section-title">为什么逆势抄底得不偿失</h2>',
      '    <p class="story-p">',
      '      哪怕每天只回撤两三个点，<span class="em-gold">一天损耗掉的钱也差不多是一台高配新手机的价钱</span>。',
      '    </p>',
      '  </div>',
      '</body>',
      '</html>',
    ].join('\n');

    getSessionFileContent.mockResolvedValue({
      path: '/w/proto/poster.html',
      size: htmlSource.length,
      text: htmlSource,
      reason: null,
    });

    const onPackPrompt = vi.fn();
    open({ files: htmlFiles, index: 0, onPackPrompt });

    await waitFor(() => expect(screen.getByTestId('file-viewer-html-preview')).toBeTruthy());
    const iframe = screen.getByTestId('file-viewer-html-preview') as HTMLIFrameElement;

    // 模拟在 iframe 子文档中划选跨行、跨内联标签的网页文本
    const selectedQuote =
      '01\n为什么逆势抄底得不偿失\n哪怕每天只回撤两三个点，一天损耗掉的钱也差不多是一台高配新手机的价钱。';
    const removeAllRanges = vi.fn();
    const fakeSelection = {
      isCollapsed: false,
      toString: () => selectedQuote,
      removeAllRanges,
    } as unknown as Selection;

    if (iframe.contentWindow) {
      vi.spyOn(iframe.contentWindow, 'getSelection').mockReturnValue(fakeSelection);
    }
    fireEvent.load(iframe);
    if (iframe.contentDocument) {
      fireEvent.mouseUp(iframe.contentDocument);
    } else {
      fireEvent.mouseUp(iframe);
    }

    // 1. 划词松手后：不立即弹输入框、不清除选区（保留给用户直接 ⌘C 复制），只浮出「批注 L8–L11」选择按钮
    expect(screen.queryByTestId('file-viewer-inline-editor')).toBeNull();
    expect(removeAllRanges).not.toHaveBeenCalled();
    const annotateBtn = await screen.findByTestId('file-viewer-selection-annotate');
    expect(annotateBtn.textContent).toContain('L8–L11');

    // 2. 用户点击「批注」按钮后，才展开批注输入框并清理选区
    fireEvent.click(annotateBtn);
    const editor = await screen.findByTestId('file-viewer-inline-editor');
    expect(screen.queryByTestId('file-viewer-selection-annotate')).toBeNull();
    expect(editor.textContent).toContain('poster.html');
    expect(editor.textContent).toContain('L8–L11');
    expect(editor.textContent).toContain('为什么逆势抄底得不偿失');
    expect(removeAllRanges).toHaveBeenCalled();

    fireEvent.change(screen.getByTestId('file-viewer-inline-input'), {
      target: { value: '把手机比喻改成更平实的损耗金额陈述' },
    });
    fireEvent.click(screen.getByTestId('file-viewer-inline-save'));

    expect(screen.getByTestId('file-viewer-annotation-item').textContent).toContain('L8–L11');
    expect(screen.getByTestId('file-viewer-annotation-item').textContent).toContain(
      '把手机比喻改成更平实的损耗金额陈述'
    );
    await waitFor(() => expect(putSessionFileAnnotations).toHaveBeenCalledTimes(1));

    // 验证 resolvePreviewSelectionLines 对同行跨 <span> 标签也能精准命中第 11 行
    const lines = htmlSource.split('\n');
    expect(
      resolvePreviewSelectionLines(
        htmlSource,
        lines,
        '哪怕每天只回撤两三个点，一天损耗掉的钱也差不多是一台高配新手机的价钱。'
      )
    ).toEqual({ lineStart: 11, lineEnd: 11 });
  });

  it('当且仅当 md / txt 等文稿类型文件才在「改动」旁显示「编辑」，代码与 HTML 文件不显示', async () => {
    // 1. 默认 a.py 代码文件：不显示 Edit 按钮
    const { unmount } = render(
      <FileViewer
        sessionId="sid-1"
        files={FILES}
        index={0}
        onClose={vi.fn()}
        onStep={vi.fn()}
        onReveal={vi.fn()}
      />
    );
    await waitFor(() => expect(screen.getByText(/x = 1/)).toBeTruthy());
    expect(screen.queryByTestId('file-viewer-mode-edit')).toBeNull();
    unmount();

    // 2. HTML 文件：也不显示 Edit 按钮
    const htmlFiles: SessionFileRow[] = [
      { path: '/w/proto/index.html', action: 'created', count: 1, first_seq: 1 },
    ];
    getSessionFileContent.mockResolvedValue({
      path: '/w/proto/index.html',
      size: 24,
      text: '<h1>Hello</h1>',
      reason: null,
    });
    const { unmount: unmountHtml } = render(
      <FileViewer
        sessionId="sid-1"
        files={htmlFiles}
        index={0}
        onClose={vi.fn()}
        onStep={vi.fn()}
        onReveal={vi.fn()}
      />
    );
    await waitFor(() => expect(screen.getByTestId('file-viewer-html-preview')).toBeTruthy());
    expect(screen.queryByTestId('file-viewer-mode-edit')).toBeNull();
    unmountHtml();

    // 3. txt 文件：在「改动」旁显示「编辑」
    const txtFiles: SessionFileRow[] = [
      { path: '/w/notes/todo.txt', action: 'modified', count: 1, first_seq: 1 },
    ];
    getSessionFileContent.mockResolvedValue({
      path: '/w/notes/todo.txt',
      size: 12,
      text: 'first line\n',
      reason: null,
    });
    render(
      <FileViewer
        sessionId="sid-1"
        files={txtFiles}
        index={0}
        onClose={vi.fn()}
        onStep={vi.fn()}
        onReveal={vi.fn()}
      />
    );
    await waitFor(() => expect(screen.getByText(/first line/)).toBeTruthy());
    expect(screen.getByTestId('file-viewer-mode-edit')).toBeTruthy();
  });

  it('在 Edit 模式修改 .md 文件并保存后，版本比较（改动）展示最新对比，且可直接 send 到对话区域告知 Agent 修改了文件名', async () => {
    const mdPath =
      '/Users/frago/.frago/data/etf/20261024-entrusted-trading-settlement-poster/poster.md';
    const mdFiles: SessionFileRow[] = [
      { path: mdPath, action: 'modified', count: 2, first_seq: 1 },
    ];
    const oldText = '# 合作方案\n交易方式探讨记录\n';
    const newText = '# 关于当前交易情况与委托方案的建议\n';

    getSessionFileContent.mockResolvedValue({
      path: mdPath,
      size: oldText.length,
      text: oldText,
      reason: null,
    });
    // 假设此前点开过一次改动
    getSessionFileDiff.mockResolvedValue({
      path: mdPath,
      size: oldText.length,
      reason: null,
      before: 'not-git',
      source: null,
      rows: [
        [null, { sign: '+', no: 1, text: '# 合作方案' }],
        [null, { sign: '+', no: 2, text: '交易方式探讨记录' }],
      ],
    });
    putSessionFileContent.mockResolvedValue({
      path: mdPath,
      size: newText.length,
      text: newText,
      reason: null,
      diff: {
        path: mdPath,
        size: newText.length,
        reason: null,
        before: null,
        source: '编辑前快照',
        rows: [
          [
            { sign: '-', no: 1, text: '# 合作方案' },
            { sign: '+', no: 1, text: '# 关于当前交易情况与委托方案的建议' },
          ],
          [{ sign: '-', no: 2, text: '交易方式探讨记录' }, null],
        ],
      },
    });

    const onSendFileEdit = vi.fn();
    const { onClose } = open({ files: mdFiles, index: 0, onSendFileEdit });

    await waitFor(() => expect(screen.getByTestId('file-viewer-md-preview')).toBeTruthy());

    // 先点一次「改动」看旧对照
    fireEvent.click(screen.getByTestId('file-viewer-mode-changes'));
    const oldDiff = await screen.findByTestId('file-diff');
    expect(oldDiff.textContent).toContain('# 合作方案');

    // 切到「编辑」模式修改文本并保存
    fireEvent.click(screen.getByTestId('file-viewer-mode-edit'));
    const textarea = screen.getByTestId('file-viewer-edit-textarea') as HTMLTextAreaElement;
    expect(textarea.value).toBe(oldText);

    fireEvent.change(textarea, { target: { value: newText } });
    fireEvent.click(screen.getByTestId('file-viewer-edit-save'));

    await waitFor(() =>
      expect(putSessionFileContent).toHaveBeenCalledWith('sid-1', mdPath, newText)
    );

    // 切到「改动」模式：版本比较立即展示编辑后的最新结果
    fireEvent.click(screen.getByTestId('file-viewer-mode-changes'));
    const updatedDiff = await screen.findByTestId('file-diff');
    expect(updatedDiff.textContent).toContain('编辑前快照');
    expect(updatedDiff.textContent).toContain('# 关于当前交易情况与委托方案的建议');

    // 点击「发送修改到对话」，直接通知 Agent 人类修改了该文件并关闭浮窗
    fireEvent.click(screen.getByTestId('file-viewer-edit-send'));
    await waitFor(() => expect(onSendFileEdit).toHaveBeenCalledTimes(1));
    const payload = onSendFileEdit.mock.calls[0][0];
    expect(payload.path).toBe(mdPath);
    expect(payload.fileName).toBe('poster.md');
    expect(payload.text).toContain('poster.md');
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('传入 initialMode="changes" 时直接以改动对照模式打开（供 DeliveryTriad diff pill 跳转使用）', async () => {
    getSessionFileDiff.mockResolvedValue({
      path: '/w/src/a.py',
      size: 20,
      reason: null,
      before: 'HEAD',
      source: 'git HEAD',
      rows: [
        [
          { sign: '-', no: 1, text: 'x = 1' },
          { sign: '+', no: 1, text: 'x = 2' },
        ],
      ],
    });
    open({ initialMode: 'changes' });
    const diff = await screen.findByTestId('file-diff');
    expect(diff.textContent).toContain('x = 2');
    expect(getSessionFileDiff).toHaveBeenCalledWith('sid-1', '/w/src/a.py');
  });

  it('绝对路径文件打开时 Pin 按钮正常写入 useFilePins 并可切换取消 Pin', async () => {
    open();
    const pinBtn = await screen.findByTestId('file-viewer-pin');
    expect((pinBtn as HTMLButtonElement).disabled).toBe(false);
    expect(pinBtn.getAttribute('aria-pressed')).toBe('false');
    expect(pinBtn.getAttribute('aria-label')).toBe(i18n.t('files.pin'));

    fireEvent.click(pinBtn);
    expect(useFilePins.getState().pins).toEqual([{ path: '/w/src/a.py', is_dir: false }]);
    expect(pinBtn.getAttribute('aria-pressed')).toBe('true');
    expect(pinBtn.getAttribute('aria-label')).toBe(i18n.t('files.unpin'));

    fireEvent.click(pinBtn);
    expect(useFilePins.getState().pins).toEqual([]);
    expect(pinBtn.getAttribute('aria-pressed')).toBe('false');
    expect(pinBtn.getAttribute('aria-label')).toBe(i18n.t('files.pin'));
  });

  it('相对路径文件自动解析为绝对路径后再 Pin，并在会话内容 403 时回退读取 /api/file 正常预览', async () => {
    const relPath = 'upstream-meeting-report.md';
    const resolvedAbs = '/w/docs/upstream-meeting-report.md';
    probeSessionPath.mockResolvedValueOnce({
      path: relPath,
      resolved: resolvedAbs,
      exists: true,
      is_file: true,
      size: 24,
    });
    getSessionFileContent.mockRejectedValueOnce(
      new Error(`403: Refused: ${relPath} is not a file this session changed`)
    );
    const fetchMock = vi.fn().mockResolvedValue({
      ok: true,
      text: async () => '# 会议纪要\n\n回退预览成功',
    });
    vi.stubGlobal('fetch', fetchMock);

    open({
      files: [{ path: relPath, action: 'created', count: 1, first_seq: 0 }],
      index: 0,
    });

    await waitFor(() => expect(probeSessionPath).toHaveBeenCalledWith('sid-1', relPath));
    await waitFor(() =>
      expect(fetchMock).toHaveBeenCalledWith(
        `/api/file?disposition=inline&path=${encodeURIComponent(resolvedAbs)}`
      )
    );
    const mdPreview = await screen.findByTestId('file-viewer-md-preview');
    expect(mdPreview.textContent).toContain('回退预览成功');

    const pinBtn = screen.getByTestId('file-viewer-pin') as HTMLButtonElement;
    await waitFor(() => expect(pinBtn.disabled).toBe(false));
    fireEvent.click(pinBtn);
    expect(useFilePins.getState().pins).toEqual([{ path: resolvedAbs, is_dir: false }]);
  });

  it('相对路径无法解析为绝对路径时禁用 Pin 按钮且不写入 useFilePins', async () => {
    const relPath = 'missing-report.md';
    probeSessionPath.mockResolvedValueOnce({
      path: relPath,
      resolved: null,
      exists: false,
      is_file: false,
      size: null,
    });
    getSessionFileContent.mockResolvedValueOnce({
      path: relPath,
      size: 10,
      text: '# missing',
      reason: null,
    });

    open({
      files: [{ path: relPath, action: 'created', count: 1, first_seq: 0 }],
      index: 0,
    });

    await waitFor(() => expect(probeSessionPath).toHaveBeenCalledWith('sid-1', relPath));
    const pinBtn = screen.getByTestId('file-viewer-pin') as HTMLButtonElement;
    expect(pinBtn.disabled).toBe(true);
    fireEvent.click(pinBtn);
    expect(useFilePins.getState().pins).toEqual([]);
  });

  it('相对路径虽计算出 resolved 但磁盘不存在（exists=false）时同样禁用 Pin 按钮', async () => {
    const relPath = 'ghost-report.md';
    probeSessionPath.mockResolvedValueOnce({
      path: relPath,
      resolved: '/w/docs/ghost-report.md',
      exists: false,
      is_file: false,
      size: null,
    });
    getSessionFileContent.mockResolvedValueOnce({
      path: relPath,
      size: 10,
      text: '# ghost',
      reason: null,
    });

    open({
      files: [{ path: relPath, action: 'created', count: 1, first_seq: 0 }],
      index: 0,
    });

    await waitFor(() => expect(probeSessionPath).toHaveBeenCalledWith('sid-1', relPath));
    const pinBtn = screen.getByTestId('file-viewer-pin') as HTMLButtonElement;
    expect(pinBtn.disabled).toBe(true);
    fireEvent.click(pinBtn);
    expect(useFilePins.getState().pins).toEqual([]);
  });
});

describe('FileViewer 目录浏览与原位预览', () => {
  it('打开以 / 结尾的 file:// 目录链接时在弹窗内列出目录项，支持子目录钻取、文件原位预览与返回目录及 Pin 目录', async () => {
    const rootDir = '/Users/frago/.frago/data/00_下载原件-20261120/';
    const normalizedRoot = '/Users/frago/.frago/data/00_下载原件-20261120';
    const subDir = `${normalizedRoot}/sub`;
    const noteFile = `${normalizedRoot}/notes.md`;

    listDirectory.mockImplementation(async (dirPath: string) => {
      if (dirPath === normalizedRoot || dirPath === rootDir) {
        return {
          path: normalizedRoot,
          entries: [
            { name: 'sub', is_dir: true, size: 0, modified: 1_753_800_000 },
            { name: 'notes.md', is_dir: false, size: 128, modified: 1_753_800_010 },
          ],
        };
      }
      if (dirPath === subDir) {
        return {
          path: subDir,
          entries: [{ name: 'deep.txt', is_dir: false, size: 16, modified: 1_753_800_020 }],
        };
      }
      return { path: dirPath, entries: [] };
    });

    getSessionFileContent.mockImplementation(async (_sid: string, filePath: string) => {
      if (filePath === noteFile) {
        return {
          path: noteFile,
          size: 16,
          text: '# 目录笔记\n\n原位预览',
          reason: null,
        };
      }
      throw new Error(`Unexpected path: ${filePath}`);
    });

    open({
      files: [{ path: rootDir, action: 'modified', count: 1, first_seq: 0 }],
      index: 0,
    });

    const dirView = await screen.findByTestId('file-viewer-directory');
    expect(listDirectory).toHaveBeenCalledWith(normalizedRoot);
    expect(getSessionFileContent).not.toHaveBeenCalled();
    expect(dirView.textContent).toContain('sub');
    expect(dirView.textContent).toContain('notes.md');
    expect(screen.getByTestId('file-viewer-badge').textContent).toBe(
      i18n.t('workbench.files.directoryBadge')
    );

    // Pin 目录：写入 is_dir: true
    const pinBtn = screen.getByTestId('file-viewer-pin') as HTMLButtonElement;
    expect(pinBtn.disabled).toBe(false);
    fireEvent.click(pinBtn);
    expect(useFilePins.getState().pins).toEqual([{ path: normalizedRoot, is_dir: true }]);

    // 1. 点击子目录钻取，再点「返回上级」回来
    const entries = screen.getAllByTestId('file-viewer-dir-entry');
    fireEvent.click(entries[0]); // sub
    await waitFor(() => expect(listDirectory).toHaveBeenCalledWith(subDir));
    expect(screen.getByTestId('file-viewer-directory').textContent).toContain('deep.txt');

    fireEvent.click(screen.getByTestId('file-viewer-dir-up'));
    await waitFor(() =>
      expect(screen.getByTestId('file-viewer-directory').textContent).toContain('notes.md')
    );

    // 2. 点击目录内文件：原地切换为文件预览并出现「返回目录」按钮
    const refreshedEntries = screen.getAllByTestId('file-viewer-dir-entry');
    fireEvent.click(refreshedEntries[1]); // notes.md
    const mdPreview = await screen.findByTestId('file-viewer-md-preview');
    expect(mdPreview.textContent).toContain('原位预览');

    const backBtn = screen.getByTestId('file-viewer-back-to-dir');
    expect(backBtn.textContent).toContain(i18n.t('workbench.files.backToDirectory'));
    fireEvent.click(backBtn);

    await screen.findByTestId('file-viewer-directory');
    expect(screen.getByTestId('file-viewer-directory').textContent).toContain('notes.md');
  });

  it('不带尾斜杠的绝对目录路径在 /api/file 返回非 ok 时自动回退为目录列表', async () => {
    const absDirNoSlash = '/Users/frago/.frago/data/00_下载原件-20261120';
    getSessionFileContent.mockRejectedValueOnce(
      new Error(`403: Refused: ${absDirNoSlash} is not a file this session changed`)
    );
    const fetchMock = vi.fn().mockResolvedValue({
      ok: false,
      status: 400,
    });
    vi.stubGlobal('fetch', fetchMock);
    listDirectory.mockResolvedValueOnce({
      path: absDirNoSlash,
      entries: [{ name: 'contract.pdf', is_dir: false, size: 2048, modified: 1_753_800_000 }],
    });

    open({
      files: [{ path: absDirNoSlash, action: 'modified', count: 1, first_seq: 0 }],
      index: 0,
    });

    const dirView = await screen.findByTestId('file-viewer-directory');
    expect(listDirectory).toHaveBeenCalledWith(absDirNoSlash);
    expect(dirView.textContent).toContain('contract.pdf');
  });

  it('相对路径经过 probeSessionPath 判定 is_dir=true 时也直接展示目录列表', async () => {
    const relDir = '00_下载原件';
    const resolvedDir = '/w/00_下载原件';
    probeSessionPath.mockResolvedValueOnce({
      path: relDir,
      resolved: resolvedDir,
      exists: true,
      is_file: false,
      is_dir: true,
      size: null,
    });
    listDirectory.mockResolvedValueOnce({
      path: resolvedDir,
      entries: [{ name: 'brief.md', is_dir: false, size: 64, modified: 1_753_800_000 }],
    });

    open({
      files: [{ path: relDir, action: 'modified', count: 1, first_seq: 0 }],
      index: 0,
    });

    await waitFor(() => expect(probeSessionPath).toHaveBeenCalledWith('sid-1', relDir));
    const dirView = await screen.findByTestId('file-viewer-directory');
    expect(listDirectory).toHaveBeenCalledWith(resolvedDir);
    expect(dirView.textContent).toContain('brief.md');
  });
});

describe('FileViewer #L 行号高亮滚动与 scope="cited"', () => {
  it('传入 line="L2-L3" 与 scope="cited" 时默认进入 file 代码视图、高亮 L2-L3 行、滚动至首行并透传 scope', async () => {
    const mdFile = '/w/docs/spec.md';
    getSessionFileContent.mockResolvedValueOnce({
      path: mdFile,
      size: 64,
      text: 'line one\nline two\nline three\nline four',
      reason: null,
    });
    const scrollIntoViewMock = vi.fn();
    const origScrollIntoView = Element.prototype.scrollIntoView;
    Element.prototype.scrollIntoView = scrollIntoViewMock;

    try {
      open({
        files: [{ path: mdFile, action: 'modified', count: 1, first_seq: 0 }],
        index: 0,
        line: 'L2-L3',
        scope: 'cited',
      });

      await waitFor(() =>
        expect(getSessionFileContent).toHaveBeenCalledWith('sid-1', mdFile, 'cited')
      );

      const row2 = await screen.findByText('line two');
      const line2El = row2.closest('[data-line="2"]');
      const line3El = screen.getByText('line three').closest('[data-line="3"]');
      const line1El = screen.getByText('line one').closest('[data-line="1"]');
      expect(line2El?.getAttribute('data-highlighted')).toBe('true');
      expect(line3El?.getAttribute('data-highlighted')).toBe('true');
      expect(line1El?.getAttribute('data-highlighted')).toBeNull();
      expect(screen.getByTestId('file-viewer-line-anchor').textContent).toBe('#L2-L3');
      expect(scrollIntoViewMock).toHaveBeenCalledWith({ block: 'center' });
    } finally {
      Element.prototype.scrollIntoView = origScrollIntoView;
    }
  });

  it('打包填入对话框后自动标记已发送且保留在右侧列表，再次打包不重复发送，并支持手动切回重发', async () => {
    const onPackPrompt = vi.fn();
    open({ onPackPrompt });

    await waitFor(() => expect(screen.getByText(/x = 1/)).toBeTruthy());

    // 1. 添加第一条批注并打包
    fireEvent.click(screen.getByTestId('file-viewer-line-btn-1'));
    fireEvent.change(screen.getByTestId('file-viewer-inline-input'), {
      target: { value: '第一条修改意见' },
    });
    fireEvent.click(screen.getByTestId('file-viewer-inline-save'));
    await waitFor(() => expect(putSessionFileAnnotations).toHaveBeenCalledTimes(1));

    const firstId = (
      putSessionFileAnnotations.mock.calls[0][1] as { annotations: { id: string }[] }
    ).annotations[0].id;

    fireEvent.click(screen.getByTestId('file-viewer-pack-btn'));
    expect(onPackPrompt).toHaveBeenCalledTimes(1);
    expect(onPackPrompt.mock.calls[0][0].count).toBe(1);
    expect(onPackPrompt.mock.calls[0][0].text).toContain('第一条修改意见');

    // 打包节点立即将第一条标记为 sent=true 并落盘，同时保留在右侧列表
    await waitFor(() => expect(putSessionFileAnnotations).toHaveBeenCalledTimes(2));
    const afterPackPayload = putSessionFileAnnotations.mock.calls[1][1] as {
      annotations: { id: string; sent?: boolean }[];
    };
    expect(afterPackPayload.annotations[0].sent).toBe(true);

    const itemsAfterFirstPack = screen.getAllByTestId('file-viewer-annotation-item');
    expect(itemsAfterFirstPack).toHaveLength(1);
    expect(itemsAfterFirstPack[0].getAttribute('data-sent')).toBe('true');
    expect(screen.getByTestId('file-viewer-annotations-count').textContent).toBe('1');
    const packBtn = screen.getByTestId('file-viewer-pack-btn') as HTMLButtonElement;
    expect(packBtn.disabled).toBe(true);
    expect(packBtn.textContent).toContain('全部已发送');

    // 2. 新增第二条批注，仅打包第二条，不重复带入第一条
    fireEvent.click(screen.getByTestId('file-viewer-line-btn-2'));
    fireEvent.change(screen.getByTestId('file-viewer-inline-input'), {
      target: { value: '第二条修改意见' },
    });
    fireEvent.click(screen.getByTestId('file-viewer-inline-save'));
    await waitFor(() => expect(putSessionFileAnnotations).toHaveBeenCalledTimes(3));

    expect(screen.getByTestId('file-viewer-annotations-count').textContent).toBe('2');
    expect(packBtn.disabled).toBe(false);
    expect(packBtn.textContent).toContain('1');

    fireEvent.click(packBtn);
    expect(onPackPrompt).toHaveBeenCalledTimes(2);
    expect(onPackPrompt.mock.calls[1][0].count).toBe(1);
    expect(onPackPrompt.mock.calls[1][0].text).toContain('第二条修改意见');
    expect(onPackPrompt.mock.calls[1][0].text).not.toContain('第一条修改意见');
    await waitFor(() => expect(putSessionFileAnnotations).toHaveBeenCalledTimes(4));
    expect(packBtn.disabled).toBe(true);

    // 3. 点击第一条批注的「已发送」标签切回待发送，再打包会重新发出第一条
    fireEvent.click(screen.getByTestId(`file-viewer-annotation-toggle-sent-${firstId}`));
    await waitFor(() => expect(putSessionFileAnnotations).toHaveBeenCalledTimes(5));
    expect(packBtn.disabled).toBe(false);
    expect(screen.getAllByTestId('file-viewer-annotation-item')[0].getAttribute('data-sent')).toBe(
      'false'
    );

    fireEvent.click(packBtn);
    expect(onPackPrompt).toHaveBeenCalledTimes(3);
    expect(onPackPrompt.mock.calls[2][0].count).toBe(1);
    expect(onPackPrompt.mock.calls[2][0].text).toContain('第一条修改意见');
    expect(onPackPrompt.mock.calls[2][0].text).not.toContain('第二条修改意见');
  });
});

describe('FileViewer 引用/预览徽标与服务端 writable 权威门控 (PM-RELEASE-20261210-SESSION-FILE-EDIT-GATE-1)', () => {
  it('action="referenced" 显示「引用 / 预览」徽标且不显示 1/N 改过翻页器，writable=true 时开放编辑', async () => {
    const docPath = '/Users/frago/.frago/data/wechat-article-writing/article-v2.md';
    getSessionFileContent.mockResolvedValueOnce({
      path: docPath,
      size: 24,
      text: '# 标题\n正文',
      reason: null,
      writable: true,
    });

    open({
      files: [{ path: docPath, action: 'referenced', count: 1, first_seq: 0 }],
      index: 0,
      scope: 'cited',
    });

    await waitFor(() =>
      expect(getSessionFileContent).toHaveBeenCalledWith('sid-1', docPath, 'cited')
    );

    expect(screen.getByTestId('file-viewer-badge').textContent).toBe('引用 / 预览');
    expect(screen.queryByTestId('file-viewer-prev')).toBeNull();
    expect(screen.queryByTestId('file-viewer-next')).toBeNull();
    expect(screen.getByTestId('file-viewer-mode-edit')).toBeTruthy();
    expect(screen.getByTestId('file-viewer-mode-changes')).toBeTruthy();
  });

  it('服务端返回 writable=false 时隐藏编辑与改动页签，杜绝只读文件露出保存入口', async () => {
    const roPath = '/Users/frago/.frago/config.yaml';
    getSessionFileContent.mockResolvedValueOnce({
      path: roPath,
      size: 16,
      text: 'version: 1\n',
      reason: null,
      writable: false,
    });

    open({
      files: [{ path: roPath, action: 'referenced', count: 1, first_seq: 0 }],
      index: 0,
      scope: 'cited',
    });

    await waitFor(() =>
      expect(getSessionFileContent).toHaveBeenCalledWith('sid-1', roPath, 'cited')
    );

    expect(screen.getByTestId('file-viewer-badge').textContent).toBe('引用 / 预览');
    expect(screen.queryByTestId('file-viewer-mode-edit')).toBeNull();
    expect(screen.queryByTestId('file-viewer-mode-changes')).toBeNull();
  });

  it('Markdown 预览自动按当前文档 basePath 解析相对图片，点击相对链接可在浮窗内直接打开目标文件', async () => {
    const mainPath = '/Users/frago/.frago/data/demo/sample.md';
    const linkedPath = '/Users/frago/.frago/data/demo/linked.md';
    getSessionFileContent.mockImplementation(async (_sid: string, targetPath: string) => {
      if (targetPath === linkedPath) {
        return {
          path: linkedPath,
          size: 30,
          text: '# 子文档\n来自相对链接',
          reason: null,
          writable: false,
        };
      }
      return {
        path: mainPath,
        size: 120,
        text: '# 主文档\n\n![配图](./images/sample.png)\n\n查看 [子文档](./linked.md)',
        reason: null,
        writable: false,
      };
    });

    open({
      files: [{ path: mainPath, action: 'referenced', count: 1, first_seq: 0 }],
      index: 0,
      scope: 'cited',
    });

    const img = await screen.findByAltText('配图');
    expect(img.getAttribute('src')).toBe(
      `/api/file?disposition=inline&path=${encodeURIComponent('/Users/frago/.frago/data/demo/images/sample.png')}`
    );

    const link = screen.getByRole('link', { name: '子文档' });
    fireEvent.click(link);

    await waitFor(() =>
      expect(getSessionFileContent).toHaveBeenCalledWith('sid-1', linkedPath, 'cited')
    );
    expect(await screen.findByText('来自相对链接')).toBeTruthy();
  });
});



