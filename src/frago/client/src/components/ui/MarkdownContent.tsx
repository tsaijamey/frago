import {
  createContext,
  useContext,
  useMemo,
  type ComponentPropsWithoutRef,
} from 'react';
import { useTranslation } from 'react-i18next';
import ReactMarkdown, { defaultUrlTransform } from 'react-markdown';
import type { Components } from 'react-markdown';
import {
  CitationInteractionContext,
  parseFileUrl,
  parseFootnoteDefinitionsFromMarkdown,
  type CiteDefinition,
  type FileLinkTarget,
} from './citations';
import CodeBlockPre from './markdown/CodeBlock';
import {
  resolveMarkdownImageSrc,
  resolveMarkdownLinkTarget,
} from './markdown/pathResolver';
import {
  createMarkdownRemarkPlugins,
  MARKDOWN_REHYPE_PLUGINS,
} from './markdown/pipeline';

export { parseFileUrl, type FileLinkTarget };

/**
 * 会话记录流等宿主向内层 Markdown 注入的本地文件链接打开回调。
 * 未注入时点击 `file://` 链接只拦截浏览器默认跳转。
 */
export const FileLinkContext = createContext<((target: FileLinkTarget) => void) | null>(null);

const CitationDefsContext = createContext<Map<string, CiteDefinition>>(new Map());
const BasePathContext = createContext<string | undefined>(undefined);

export interface MarkdownContentProps {
  content: string;
  className?: string;
  /** 当前文档绝对路径（或目录），启用后自动解析相对图片与相对本地链接 */
  basePath?: string;
  onFileLinkClick?: (target: FileLinkTarget) => void;
  /** 仅最后一条仍在流式输出的 agent 消息传 `true`，启用未定义 `[^N]` 中性占位。 */
  streaming?: boolean;
}

const SAFE_DATA_IMAGE_URL_RE =
  /^data:image\/(png|jpe?g|gif|webp|avif|bmp|x-icon|vnd\.microsoft\.icon|svg\+xml);/i;

/**
 * `react-markdown` 默认白名单只放行 `http/https/irc/ircs/mailto/xmpp`，会把 `file://` 清成空串 `""`，
 * 导致浏览器把 `<a href="">` 解析成当前页自身地址（`http://localhost:8093/`）。
 * 这里保留 `file://` 与安全 `data:image/*` 地址交由对应组件处理，其余协议照旧走默认白名单。
 */
export function markdownUrlTransform(value: string): string {
  const trimmed = value.trim();
  if (/^file:\/\//i.test(trimmed)) return trimmed;
  if (SAFE_DATA_IMAGE_URL_RE.test(trimmed)) return trimmed;
  return defaultUrlTransform(value);
}

function MarkdownLink({
  href,
  children,
  onClick,
  ...props
}: ComponentPropsWithoutRef<'a'> & { node?: unknown }) {
  const onFileLink = useContext(FileLinkContext);
  const basePath = useContext(BasePathContext);
  const { node: _node, className, ...rest } = props;
  const fileTarget = resolveMarkdownLinkTarget(href, basePath);
  if (fileTarget) {
    const hint = fileTarget.line ? `${fileTarget.path}#${fileTarget.line}` : fileTarget.path;
    const isDirHint = fileTarget.path.endsWith('/') || fileTarget.path.endsWith('\\');
    const mergedClass = ['markdown-file-link', className].filter(Boolean).join(' ');
    return (
      <a
        href={href}
        data-file-path={fileTarget.path}
        data-file-line={fileTarget.line}
        data-file-dir={isDirHint ? 'true' : undefined}
        title={rest.title ?? hint}
        {...rest}
        className={mergedClass}
        onClick={(e) => {
          onClick?.(e);
          e.preventDefault();
          onFileLink?.(fileTarget);
        }}
      >
        {children}
      </a>
    );
  }
  const isHashAnchor = Boolean(href?.trim().startsWith('#'));
  return (
    <a
      href={href}
      target={isHashAnchor ? undefined : '_blank'}
      rel={isHashAnchor ? undefined : 'noopener noreferrer'}
      onClick={onClick}
      className={className}
      {...rest}
    >
      {children}
    </a>
  );
}

function MarkdownImage({
  src,
  alt,
  className,
  node: _node,
  ...props
}: ComponentPropsWithoutRef<'img'> & { node?: unknown }) {
  const basePath = useContext(BasePathContext);
  const resolvedSrc = resolveMarkdownImageSrc(src, basePath);
  if (!resolvedSrc) return null;
  const mergedClass = ['my-2 max-w-full h-auto rounded-[6px]', className].filter(Boolean).join(' ');
  return <img src={resolvedSrc} alt={alt ?? ''} className={mergedClass} {...props} />;
}

function CiteSpanComponent({
  children,
  node: _node,
  ...props
}: ComponentPropsWithoutRef<'span'> & {
  node?: unknown;
  'data-cite-id'?: string;
}) {
  const citeId = props['data-cite-id'] ?? '';
  const defsById = useContext(CitationDefsContext);
  const interaction = useContext(CitationInteractionContext);
  const onFileLink = useContext(FileLinkContext);
  const def = citeId ? defsById.get(citeId) : undefined;
  const isActive = Boolean(def && interaction?.activeCiteId === def.id);
  const className = `cite-span${isActive ? ' active' : ''}`;

  return (
    <span
      className={className}
      data-cite-id={citeId}
      onMouseEnter={(e) => {
        if (def) interaction?.onCiteHover(def, e.currentTarget);
      }}
      onMouseLeave={() => {
        interaction?.onCiteLeave();
      }}
      onClick={(e) => {
        if (!def) return;
        e.stopPropagation();
        if (interaction) {
          interaction.onCiteClick(def, e.currentTarget);
        } else if (def.kind === 'local' && def.filePath) {
          onFileLink?.({ path: def.filePath, line: def.line });
        }
      }}
    >
      {children}
    </span>
  );
}

function CitePillComponent({
  node: _node,
  ...props
}: {
  node?: unknown;
  'data-cite-id'?: string;
  'data-cite-label'?: string;
  'data-cite-kind'?: string;
}) {
  const citeId = props['data-cite-id'] ?? '';
  const label = props['data-cite-label'] ?? citeId;
  const defsById = useContext(CitationDefsContext);
  const interaction = useContext(CitationInteractionContext);
  const onFileLink = useContext(FileLinkContext);
  const def = citeId ? defsById.get(citeId) : undefined;
  const kind = def?.kind ?? props['data-cite-kind'];
  const isWeb = kind === 'web';
  const isActive = Boolean(def && interaction?.activeCiteId === def.id);
  const className = `cite-pill${isWeb ? ' web' : ''}${isActive ? ' active' : ''}`;

  return (
    <button
      type="button"
      className={className}
      data-cite-id={citeId}
      data-testid={`cite-pill-${citeId}`}
      aria-label={def ? `[${label}] ${def.title}` : `[${label}]`}
      onMouseEnter={(e) => {
        if (def) interaction?.onCiteHover(def, e.currentTarget);
      }}
      onMouseLeave={() => {
        interaction?.onCiteLeave();
      }}
      onClick={(e) => {
        if (!def) return;
        e.stopPropagation();
        if (interaction) {
          interaction.onCiteClick(def, e.currentTarget);
        } else if (def.kind === 'local' && def.filePath) {
          onFileLink?.({ path: def.filePath, line: def.line });
        }
      }}
    >
      {label}
      {isWeb ? ' ↗' : ''}
    </button>
  );
}

function CitePendingComponent({
  node: _node,
  ...props
}: {
  node?: unknown;
  'data-cite-pending'?: string;
}) {
  const label = props['data-cite-pending'] ?? '';
  return (
    <span
      className="cite-pill pending"
      data-cite-pending={label}
      data-testid={`cite-pill-pending-${label}`}
    >
      {label}
    </span>
  );
}

const components = {
  pre: CodeBlockPre,
  blockquote({
    children,
    node: _node,
    className,
    ...props
  }: ComponentPropsWithoutRef<'blockquote'> & { node?: unknown }) {
    return (
      <blockquote
        className={`min-w-0 max-w-full break-words [overflow-wrap:anywhere]${className ? ` ${className}` : ''}`}
        {...props}
      >
        {children}
      </blockquote>
    );
  },
  code({
    children,
    className,
    node: _node,
    ...props
  }: ComponentPropsWithoutRef<'code'> & { node?: unknown }) {
    const isInline = !className;
    if (isInline) {
      return (
        <code
          className="inline-code whitespace-pre-wrap break-words [overflow-wrap:anywhere]"
          {...props}
        >
          {children}
        </code>
      );
    }
    return (
      <code
        className={`${className} whitespace-pre-wrap break-words [overflow-wrap:anywhere]`}
        {...props}
      >
        {children}
      </code>
    );
  },
  // 表格外包一层能横向滚的框：窄栏里放不下时在框内滚，不撑宽整栏。
  table({
    children,
    node: _node,
    ...props
  }: ComponentPropsWithoutRef<'table'> & { node?: unknown }) {
    return (
      <div className="table-scroll">
        <table {...props}>{children}</table>
      </div>
    );
  },
  a: MarkdownLink,
  img: MarkdownImage,
  'frago-cite-span': CiteSpanComponent,
  'frago-cite-pill': CitePillComponent,
  'frago-cite-pending': CitePendingComponent,
} as Components;

export default function MarkdownContent({
  content,
  className = '',
  basePath,
  onFileLinkClick,
  streaming = false,
}: MarkdownContentProps) {
  const { t } = useTranslation();
  const inherited = useContext(FileLinkContext);
  const handler = onFileLinkClick ?? inherited;
  const citeInteraction = useContext(CitationInteractionContext);

  const definitions = useMemo(() => parseFootnoteDefinitionsFromMarkdown(content), [content]);
  const defsById = useMemo(() => new Map(definitions.map((d) => [d.id, d])), [definitions]);
  const remarkPlugins = useMemo(
    () => createMarkdownRemarkPlugins({ definitions, streaming, rawSource: content }),
    [definitions, streaming, content]
  );

  const body = (
    <BasePathContext.Provider value={basePath}>
      <CitationDefsContext.Provider value={defsById}>
        <div className={`markdown-content ${className}`}>
          <ReactMarkdown
            remarkPlugins={remarkPlugins}
            rehypePlugins={MARKDOWN_REHYPE_PLUGINS}
            urlTransform={markdownUrlTransform}
            components={components}
          >
            {content}
          </ReactMarkdown>
          {definitions.length > 0 ? (
            <div className="cite-sources-foot" data-testid="cite-sources-foot">
              <span className="cite-sources-label">
                {t('workbench.citations.sourcesLabel', { count: definitions.length })}
              </span>
              {definitions.map((def) =>
                def.kind === 'invalid' ? (
                  <span
                    key={def.id}
                    className="cite-src-chip invalid"
                    data-testid={`cite-src-chip-${def.id}`}
                    title={t('workbench.citations.unsafeBadge')}
                  >
                    <span className="cite-src-num">[{def.label}]</span>
                    <span className="cite-src-name">{def.title}</span>
                  </span>
                ) : (
                  <button
                    key={def.id}
                    type="button"
                    className={`cite-src-chip${citeInteraction?.activeCiteId === def.id ? ' active' : ''}`}
                    data-testid={`cite-src-chip-${def.id}`}
                    onMouseEnter={(e) => citeInteraction?.onCiteHover(def, e.currentTarget)}
                    onMouseLeave={() => citeInteraction?.onCiteLeave()}
                    onClick={(e) => {
                      e.stopPropagation();
                      if (citeInteraction) {
                        citeInteraction.onCiteClick(def, e.currentTarget);
                      } else if (def.kind === 'local' && def.filePath) {
                        handler?.({ path: def.filePath, line: def.line });
                      }
                    }}
                  >
                    <span className="cite-src-num">[{def.label}]</span>
                    <span className="cite-src-name">{def.title}</span>
                    {def.line ? <span className="cite-src-loc">:{def.line}</span> : null}
                    {def.kind === 'web' ? <span className="cite-src-loc">↗</span> : null}
                  </button>
                )
              )}
            </div>
          ) : null}
        </div>
      </CitationDefsContext.Provider>
    </BasePathContext.Provider>
  );
  return handler ? (
    <FileLinkContext.Provider value={handler}>{body}</FileLinkContext.Provider>
  ) : (
    body
  );
}
