import type { MouseEventHandler } from 'react';
import MarkdownContent, { type FileLinkTarget } from '../MarkdownContent';

export interface MarkdownDocumentViewProps {
  /** Markdown 源码正文 */
  content: string;
  /** 当前文档的绝对路径，用于解析相对路径图片与相对本地链接 */
  filePath?: string;
  /** 点击文档内 `file://` 或相对本地链接时的回调 */
  onFileLinkClick?: (target: FileLinkTarget) => void;
  /** 透传划选事件（供会话内 FileViewer 划选批注使用） */
  onMouseUp?: MouseEventHandler<HTMLDivElement>;
  /** 是否自带全高滚动外层（`/files` 右栏传 `true`，已处于滚动容器内的 `FileViewer` 传 `false`） */
  scrollable?: boolean;
  /** 附加到内层阅读容器的样式类 */
  className?: string;
  /** 测试定位标识 */
  testId?: string;
}

/**
 * 统一整份 Markdown 文档预览容器外壳：
 * 供 `/files` 右栏 `FilePreview` 与会话内浮窗 `FileViewer` 共同调用，
 * 保证阅读列宽、排印节奏、路径解析与链接跳转 100% 一致。
 */
export default function MarkdownDocumentView({
  content,
  filePath,
  onFileLinkClick,
  onMouseUp,
  scrollable = true,
  className = '',
  testId = 'markdown-document-view',
}: MarkdownDocumentViewProps) {
  const inner = (
    <div
      data-testid={testId}
      onMouseUp={onMouseUp}
      className={`mx-auto w-full max-w-[860px] flex-1 px-6 py-5 text-[13.5px] leading-[1.7] text-text-primary ${className}`.trim()}
    >
      <MarkdownContent
        content={content}
        basePath={filePath}
        onFileLinkClick={onFileLinkClick}
      />
    </div>
  );

  if (!scrollable) {
    return inner;
  }

  return (
    <div className="h-full min-h-0 w-full overflow-auto bg-bg-base">
      {inner}
    </div>
  );
}
