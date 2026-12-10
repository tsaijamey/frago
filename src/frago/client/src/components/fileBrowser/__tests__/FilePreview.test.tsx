import { beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import i18n from '@/i18n';

const prepareFileView = vi.fn();

vi.mock('@/api', () => ({
  prepareFileView: (path: string) => prepareFileView(path),
  rawFileUrl: (path: string) => `/api/file?disposition=inline&path=${encodeURIComponent(path)}`,
  absoluteUrl: (path: string) => path,
}));

import FilePreview from '../FilePreview';

beforeAll(async () => {
  await i18n.changeLanguage('zh');
});

beforeEach(() => {
  prepareFileView.mockReset();
  prepareFileView.mockResolvedValue({
    content_id: 'html-1',
    url: '/viewer/content/html-1/index.html',
    title: 'index.html',
  });
});

describe('FilePreview — 统一前端 Markdown 渲染与 HTML 保留', () => {
  it('Markdown 文件走前端 MarkdownDocumentView，不调用服务端 prepareFileView，且解析相对图片与相对链接', async () => {
    const md = [
      '# 统一渲染验证',
      '',
      '- [x] 已完成任务',
      '~~旧方案~~ 与 https://example.com',
      '',
      '![示例图](./images/sample.png)',
      '',
      '见 [子文档](./linked.md#L10-L20)',
      '',
      '<details><summary>展开详情</summary><p>折叠内容</p></details>',
      '',
      '<script>window.__xss = 1;</script>',
      '<img src="x" onerror="window.__xss = 2" alt="bad" />',
    ].join('\n');

    vi.stubGlobal(
      'fetch',
      vi.fn(async () => new Response(md, { status: 200 }))
    );

    const onNavigateFile = vi.fn();
    const { container } = render(
      <FilePreview
        path="/Users/frago/demo/sample.md"
        name="sample.md"
        size={md.length}
        onNavigateFile={onNavigateFile}
      />
    );

    expect(await screen.findByTestId('files-md-preview')).toBeTruthy();
    expect(prepareFileView).not.toHaveBeenCalled();
    expect(container.querySelector('iframe')).toBeNull();

    // GFM 任务列表、删除线、裸链接
    const checkbox = container.querySelector('input[type="checkbox"]') as HTMLInputElement | null;
    expect(checkbox).not.toBeNull();
    expect(checkbox?.checked).toBe(true);
    expect(container.querySelector('del')?.textContent).toBe('旧方案');

    // 相对路径图片映射为 /api/file?disposition=inline
    const sampleImg = screen.getByAltText('示例图') as HTMLImageElement;
    expect(sampleImg.getAttribute('src')).toBe(
      `/api/file?disposition=inline&path=${encodeURIComponent('/Users/frago/demo/images/sample.png')}`
    );

    // 相对本地链接点击回调
    const relLink = screen.getByRole('link', { name: '子文档' });
    fireEvent.click(relLink);
    expect(onNavigateFile).toHaveBeenCalledWith({
      path: '/Users/frago/demo/linked.md',
      line: 'L10-L20',
    });

    // 安全 HTML 正常渲染，XSS 被彻底剥离
    expect(container.querySelector('details summary')?.textContent).toBe('展开详情');
    expect(container.querySelector('script')).toBeNull();
    const badImg = container.querySelector('img[alt="bad"]');
    expect(badImg?.getAttribute('onerror')).toBeNull();
  });

  it('HTML 文件仍走服务端 ViewerFrame 预览，不受 Markdown 统一改造破坏', async () => {
    const { container } = render(
      <FilePreview path="/Users/frago/demo/page.html" name="page.html" size={512} />
    );

    await waitFor(() => expect(prepareFileView).toHaveBeenCalledWith('/Users/frago/demo/page.html'));
    const iframe = await waitFor(() => {
      const el = container.querySelector('iframe');
      expect(el).not.toBeNull();
      return el!;
    });
    expect(iframe.getAttribute('src')).toBe('/viewer/content/html-1/index.html');
  });

  it('超过 1MB 的 Markdown 文件触发过大提示而非卡死浏览器', () => {
    render(
      <FilePreview
        path="/Users/frago/demo/huge.md"
        name="huge.md"
        size={2 * 1024 * 1024}
      />
    );
    expect(prepareFileView).not.toHaveBeenCalled();
    expect(screen.queryByTestId('files-md-preview')).toBeNull();
  });
});
