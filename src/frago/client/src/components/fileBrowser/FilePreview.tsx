/**
 * FilePreview — 文件浏览器右半边那一栏：左边选中的那一份摆在这里。
 *
 * **按类分派，不按内容猜。** 图片、音视频、pdf 交给浏览器自己的标签去取（`<img>`、
 * `<video>`、`<iframe>`）；html 页面仍交给服务端 viewer 渲染；
 * markdown 与会话内共享同一套前端公共渲染模块（`MarkdownDocumentView` → `MarkdownContent`），
 * 原生解析相对路径图片、本地 `file://` 与相对链接、安全内嵌 HTML、GFM 扩展、代码高亮与 Mermaid，
 * 与主界面明暗双主题实时同步，零临时磁盘拷贝；代码取回来在页面里染色。
 *
 * **取不到就照实说。** 过大、不是文本、服务端不给，各是各的话。NEVER 摆半份当整份。
 */

import { useEffect, useMemo, useState, type ReactNode } from 'react';
import { useTranslation } from 'react-i18next';
import { FileQuestion, Loader2 } from 'lucide-react';
import { absoluteUrl, prepareFileView, rawFileUrl } from '@/api';
import { langOf } from '@/components/sessionWorkbench/filePaths';
import { humanSize } from '@/components/sessionWorkbench/FileViewer';
import { useHighlightedHtml } from '@/hooks/useHighlightedHtml';
import MarkdownDocumentView from '@/components/ui/markdown/MarkdownDocumentView';
import type { FileLinkTarget } from '@/components/ui/MarkdownContent';
import { kindOf } from './fileKind';

/** 当文本读回来的上限。过了这一档就不摆内容——读回来也没有人一行行看。 */
const MAX_TEXT_BYTES = 1024 * 1024;

export interface FilePreviewProps {
  /** 绝对路径，服务端认的就是这一份。 */
  path: string;
  name: string;
  /** 清单里报的字节数；目录为 null。 */
  size: number | null;
  /** 点击 Markdown 文档内 `file://` 或相对本地链接时的导航回调。 */
  onNavigateFile?: (target: FileLinkTarget) => void;
}

/** 取一份文件的文本。返回 `null` 文本表示这一份不是文本。 */
function useFileText(path: string, enabled: boolean) {
  const [text, setText] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (!enabled) return;
    let alive = true;
    setText(null);
    setError(null);
    setLoading(true);
    fetch(rawFileUrl(path))
      .then((res) => {
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        return res.text();
      })
      .then((body) => {
        if (!alive) return;
        // 头一段里有 NUL 就当它不是文本。服务端分「读不成文本」用的也是这条界线，
        // 界面这一侧认同一件事，别在两处各定一个说法。
        setText(body.slice(0, 4096).includes('\u0000') ? null : body);
      })
      .catch((e: unknown) => {
        if (alive) setError(e instanceof Error ? e.message : String(e));
      })
      .finally(() => {
        if (alive) setLoading(false);
      });
    return () => {
      alive = false;
    };
  }, [path, enabled]);

  return { text, loading, error };
}

/** 摆一段话的地方：四个角居中，图标在上。 */
function Notice({ icon, title, detail }: { icon: ReactNode; title: string; detail?: string }) {
  return (
    <div className="flex h-full flex-col items-center justify-center gap-2 px-6 text-center text-[12px] leading-relaxed text-text-muted">
      {icon}
      <span>{title}</span>
      {detail ? <span className="max-w-[380px] text-text-dim">{detail}</span> : null}
    </div>
  );
}

/** 交给服务端渲染的 HTML 文档：先把这一份准备成 viewer 的一份，再嵌它那个页面。 */
function ViewerFrame({ path, name }: { path: string; name: string }) {
  const { t } = useTranslation();
  const [url, setUrl] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let alive = true;
    setUrl(null);
    setError(null);
    prepareFileView(path)
      .then((prep) => {
        if (alive) setUrl(absoluteUrl(prep.url));
      })
      .catch((e: unknown) => {
        if (alive) setError(e instanceof Error ? e.message : String(e));
      });
    return () => {
      alive = false;
    };
  }, [path]);

  if (error) return <Notice icon={<FileQuestion size={28} strokeWidth={1.4} />} title={t('files.previewFailed')} detail={error} />;
  if (url === null)
    return (
      <p className="flex h-full items-center justify-center gap-2 text-[12px] text-text-muted">
        <Loader2 size={14} className="animate-spin" />
        {t('files.loadingContent')}
      </p>
    );
  return <iframe title={name} src={url} className="h-full w-full border-0 bg-bg-base" />;
}

/** Markdown 文档：与会话内复用同一套公共渲染底座，实时跟随主界面双主题。 */
function MarkdownPreview({
  path,
  onNavigateFile,
}: {
  path: string;
  onNavigateFile?: (target: FileLinkTarget) => void;
}) {
  const { t } = useTranslation();
  const { text, loading, error } = useFileText(path, true);

  if (error)
    return (
      <Notice
        icon={<FileQuestion size={28} strokeWidth={1.4} />}
        title={t('files.previewFailed')}
        detail={error}
      />
    );
  if (loading)
    return (
      <p className="flex h-full items-center justify-center gap-2 text-[12px] text-text-muted">
        <Loader2 size={14} className="animate-spin" />
        {t('files.loadingContent')}
      </p>
    );
  if (text === null)
    return (
      <Notice
        icon={<FileQuestion size={28} strokeWidth={1.4} />}
        title={t('files.notText')}
        detail={t('files.binaryHint')}
      />
    );

  return (
    <MarkdownDocumentView
      testId="files-md-preview"
      content={text}
      filePath={path}
      onFileLinkClick={onNavigateFile}
    />
  );
}

/** 代码与认不出来的那些：取回正文，在页面里摆，跟界面主题走。 */
function TextPreview({ path, name }: { path: string; name: string }) {
  const { t } = useTranslation();
  const { text, loading, error } = useFileText(path, true);
  const lang = useMemo(() => langOf(name), [name]);
  const html = useHighlightedHtml(text, lang);

  if (error)
    return <Notice icon={<FileQuestion size={28} strokeWidth={1.4} />} title={t('files.previewFailed')} detail={error} />;
  if (loading)
    return (
      <p className="flex h-full items-center justify-center gap-2 text-[12px] text-text-muted">
        <Loader2 size={14} className="animate-spin" />
        {t('files.loadingContent')}
      </p>
    );
  if (text === null)
    return (
      <Notice
        icon={<FileQuestion size={28} strokeWidth={1.4} />}
        title={t('files.notText')}
        detail={t('files.binaryHint')}
      />
    );

  return (
    <pre className="h-full min-w-0 max-w-full overflow-auto whitespace-pre-wrap break-words [overflow-wrap:anywhere] bg-bg-base px-5 py-4 font-mono text-[12.5px] leading-[1.65] text-text-secondary">
      {html !== null ? (
        <code
          className="hljs whitespace-pre-wrap break-words [overflow-wrap:anywhere]"
          dangerouslySetInnerHTML={{ __html: html }}
        />
      ) : (
        <code className="hljs whitespace-pre-wrap break-words [overflow-wrap:anywhere]">{text}</code>
      )}
    </pre>
  );
}

export default function FilePreview({ path, name, size, onNavigateFile }: FilePreviewProps) {
  const { t } = useTranslation();
  const kind = useMemo(() => kindOf(name), [name]);

  if (kind === 'image') {
    return (
      <div className="flex h-full items-center justify-center overflow-auto bg-bg-base p-4">
        <img src={rawFileUrl(path)} alt={name} className="max-h-full max-w-full object-contain" />
      </div>
    );
  }

  if (kind === 'video') {
    return (
      <div className="flex h-full items-center justify-center bg-bg-base p-4">
        <video src={rawFileUrl(path)} controls className="max-h-full max-w-full" />
      </div>
    );
  }

  if (kind === 'audio') {
    return (
      <div className="flex h-full items-center justify-center bg-bg-base p-4">
        <audio src={rawFileUrl(path)} controls className="w-[min(520px,100%)]" />
      </div>
    );
  }

  if (kind === 'pdf') {
    // pdf 走浏览器自带的阅读器：`disposition=inline` 不能省，带了 attachment 它就变成下载。
    return <iframe title={name} src={rawFileUrl(path)} className="h-full w-full border-0 bg-bg-base" />;
  }

  // html 仍走服务端 viewer 管线，保留完整独立页面体验。
  if (kind === 'html') return <ViewerFrame path={path} name={name} />;

  if (kind === 'binary') {
    return (
      <Notice
        icon={<FileQuestion size={28} strokeWidth={1.4} />}
        title={t('files.notText')}
        detail={t('files.binaryHint')}
      />
    );
  }

  if (size !== null && size > MAX_TEXT_BYTES) {
    return (
      <Notice
        icon={<FileQuestion size={28} strokeWidth={1.4} />}
        title={t('files.tooLarge', { size: humanSize(size) })}
      />
    );
  }

  if (kind === 'markdown') {
    return <MarkdownPreview path={path} onNavigateFile={onNavigateFile} />;
  }

  return <TextPreview path={path} name={name} />;
}
