import { describe, expect, it } from 'vitest';
import {
  dirnameOfBasePath,
  joinAndNormalizePath,
  resolveMarkdownImageSrc,
  resolveMarkdownLinkTarget,
} from '../pathResolver';

describe('pathResolver — dirnameOfBasePath & joinAndNormalizePath', () => {
  it('从文件路径取父目录，目录路径保持自身', () => {
    expect(dirnameOfBasePath('/Users/frago/docs/guide.md')).toBe('/Users/frago/docs');
    expect(dirnameOfBasePath('/Users/frago/docs/')).toBe('/Users/frago/docs');
    expect(dirnameOfBasePath('/README.md')).toBe('/');
    expect(dirnameOfBasePath('C:\\Users\\frago\\docs\\guide.md')).toBe('C:/Users/frago/docs');
  });

  it('正确合并相对路径并折叠 . 与 ..，保留目录末尾斜杠', () => {
    expect(joinAndNormalizePath('/Users/frago/docs', './images/a.png')).toBe(
      '/Users/frago/docs/images/a.png'
    );
    expect(joinAndNormalizePath('/Users/frago/docs/sub', '../assets/b.svg')).toBe(
      '/Users/frago/docs/assets/b.svg'
    );
    expect(joinAndNormalizePath('/Users/frago/docs', './nested/')).toBe(
      '/Users/frago/docs/nested/'
    );
    expect(joinAndNormalizePath('C:/Users/frago/docs', '../img/pic.png')).toBe(
      'C:/Users/frago/img/pic.png'
    );
  });
});

describe('pathResolver — resolveMarkdownImageSrc', () => {
  it('保留 http/https、/api/file 与安全 data:image/*', () => {
    expect(resolveMarkdownImageSrc('https://example.com/a.png', '/Users/frago/a.md')).toBe(
      'https://example.com/a.png'
    );
    expect(resolveMarkdownImageSrc('/api/file?disposition=inline&path=%2Ftmp%2Fa.png')).toBe(
      '/api/file?disposition=inline&path=%2Ftmp%2Fa.png'
    );
    const dataUrl = 'data:image/png;base64,iVBORw0KGgo=';
    expect(resolveMarkdownImageSrc(dataUrl, '/Users/frago/a.md')).toBe(dataUrl);
  });

  it('拦截危险协议与非图片 data URI', () => {
    expect(resolveMarkdownImageSrc('javascript:alert(1)', '/Users/frago/a.md')).toBe('');
    expect(resolveMarkdownImageSrc('data:text/html,<script>alert(1)</script>')).toBe('');
  });

  it('将 file:// 与基于 basePath 的相对图片路径映射为 /api/file?disposition=inline', () => {
    expect(resolveMarkdownImageSrc('file:///Users/frago/My%20Docs/pic.png')).toBe(
      `/api/file?disposition=inline&path=${encodeURIComponent('/Users/frago/My Docs/pic.png')}`
    );
    expect(
      resolveMarkdownImageSrc('./images/sample.png', '/Users/frago/data/demo/sample.md')
    ).toBe(
      `/api/file?disposition=inline&path=${encodeURIComponent('/Users/frago/data/demo/images/sample.png')}`
    );
    expect(
      resolveMarkdownImageSrc('../shared/logo.svg', '/Users/frago/data/demo/sample.md')
    ).toBe(
      `/api/file?disposition=inline&path=${encodeURIComponent('/Users/frago/data/shared/logo.svg')}`
    );
  });

  it('未传 basePath 时相对路径保持原样不误拼接', () => {
    expect(resolveMarkdownImageSrc('./images/sample.png')).toBe('./images/sample.png');
  });
});

describe('pathResolver — resolveMarkdownLinkTarget', () => {
  it('解析 file:// 链接与行号锚点', () => {
    expect(resolveMarkdownLinkTarget('file:///Users/frago/a.md#L10-L20')).toEqual({
      path: '/Users/frago/a.md',
      line: 'L10-L20',
    });
  });

  it('基于 basePath 解析相对文件与目录链接（含 #L 行号锚点）', () => {
    expect(
      resolveMarkdownLinkTarget('./linked.md#L10-L20', '/Users/frago/demo/sample.md')
    ).toEqual({
      path: '/Users/frago/demo/linked.md',
      line: 'L10-L20',
    });
    expect(resolveMarkdownLinkTarget('../sub/', '/Users/frago/demo/sample.md')).toEqual({
      path: '/Users/frago/sub/',
    });
  });

  it('排除外链、mailto、页内锚点与危险协议', () => {
    expect(resolveMarkdownLinkTarget('https://example.com', '/Users/frago/a.md')).toBeNull();
    expect(resolveMarkdownLinkTarget('mailto:hi@example.com', '/Users/frago/a.md')).toBeNull();
    expect(resolveMarkdownLinkTarget('#section-1', '/Users/frago/a.md')).toBeNull();
    expect(resolveMarkdownLinkTarget('javascript:alert(1)', '/Users/frago/a.md')).toBeNull();
    expect(resolveMarkdownLinkTarget('./linked.md')).toBeNull();
  });
});
