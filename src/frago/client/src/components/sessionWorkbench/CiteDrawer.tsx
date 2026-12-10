import { useEffect, useMemo, useRef, useState, type CSSProperties } from 'react';
import { useTranslation } from 'react-i18next';
import { Check, Copy, FileText, FolderOpen, Maximize2, X } from 'lucide-react';
import { getSessionFileContent } from '@/api';
import MarkdownContent from '@/components/ui/MarkdownContent';
import { parseLineAnchorRange, type CiteDefinition } from '@/components/ui/citations';
import type { SessionFileContent } from '@/types/api';
import { baseOf, mediaKindOf, previewKindOf, withTilde } from './filePaths';

function fileRawUrl(path: string): string {
  return `/api/file?disposition=inline&path=${encodeURIComponent(path)}`;
}

export type CiteDrawerTarget =
  | { mode: 'cite'; def: CiteDefinition }
  | { mode: 'file'; path: string; line?: string };

export interface CiteDrawerProps {
  sessionId: string;
  target: CiteDrawerTarget;
  /** 用户拖拽或快捷切换后的宽度百分比（32–64）；未设置时走默认 clamp(460px, 46%, 920px) */
  widthPct?: number | null;
  /** 是否处于加宽档位（>= 54%） */
  isWide?: boolean;
  /** 顶栏「加宽 / 标准」一键切换回调；省略时不渲染该按钮 */
  onToggleWide?: () => void;
  onClose: () => void;
  onReveal: (path: string) => void;
  onOpenFullViewer: (path: string, line?: string) => void;
}

function mapFileError(
  err: unknown,
  reason: SessionFileContent['reason'] | undefined,
  t: (key: string, opts?: Record<string, unknown>) => string
): string {
  if (reason === 'too-large') return t('workbench.citations.tooLarge');
  if (reason === 'not-text') return t('workbench.citations.notText');
  if (reason === 'unreadable') return t('workbench.citations.unreadable');
  const msg = err instanceof Error ? err.message : String(err ?? '');
  if (/403|refused|forbidden|outside/i.test(msg)) return t('workbench.citations.unsafeBlocked');
  if (/404|not found|missing/i.test(msg)) return t('workbench.citations.missingFile');
  return msg || t('workbench.citations.unreadable');
}

export default function CiteDrawer({
  sessionId,
  target,
  widthPct = null,
  isWide = false,
  onToggleWide,
  onClose,
  onReveal,
  onOpenFullViewer,
}: CiteDrawerProps) {
  const { t } = useTranslation();
  const bodyRef = useRef<HTMLDivElement>(null);
  const copyTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  const filePath = target.mode === 'cite' ? (target.def.filePath ?? '') : target.path;
  const lineAnchor = target.mode === 'cite' ? target.def.line : target.line;
  const lineRange = useMemo(() => parseLineAnchorRange(lineAnchor), [lineAnchor]);
  const previewKind = useMemo(
    () => (target.mode === 'file' ? previewKindOf(filePath) : null),
    [target.mode, filePath]
  );
  const mediaKind = useMemo(
    () => (target.mode === 'file' ? mediaKindOf(filePath) : null),
    [target.mode, filePath]
  );
  const hlStart =
    target.mode === 'cite'
      ? (target.def.hlStart ?? lineRange?.startLine)
      : lineRange?.startLine;
  const hlEnd =
    target.mode === 'cite'
      ? (target.def.hlEnd ?? lineRange?.endLine ?? hlStart)
      : lineRange?.endLine;

  const [fileContent, setFileContent] = useState<SessionFileContent | null>(null);
  const [loading, setLoading] = useState(false);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);
  const [copied, setCopied] = useState(false);

  useEffect(() => {
    return () => {
      if (copyTimerRef.current !== null) clearTimeout(copyTimerRef.current);
    };
  }, []);

  useEffect(() => {
    if (!sessionId || !filePath) {
      setFileContent(null);
      setErrorMsg(t('workbench.citations.missingFile'));
      return;
    }
    let alive = true;
    setLoading(true);
    setErrorMsg(null);
    setFileContent(null);

    getSessionFileContent(sessionId, filePath, 'cited')
      .then((res) => {
        if (!alive) return;
        setFileContent(res);
        if (res.text === null || res.reason) {
          if (mediaKind && res.reason === 'not-text') {
            setErrorMsg(null);
          } else {
            setErrorMsg(mapFileError(null, res.reason, t));
          }
        }
        setLoading(false);
      })
      .catch((err: unknown) => {
        if (!alive) return;
        setErrorMsg(mapFileError(err, undefined, t));
        setLoading(false);
      });

    return () => {
      alive = false;
    };
  }, [sessionId, filePath, mediaKind, t]);

  const lines = useMemo(
    () => (typeof fileContent?.text === 'string' ? fileContent.text.split(/\r?\n/) : []),
    [fileContent?.text]
  );

  useEffect(() => {
    if (!fileContent?.text || !hlStart) return;
    const container = bodyRef.current;
    if (!container) return;
    const targetRow = container.querySelector<HTMLElement>(`[data-line="${hlStart}"]`);
    if (targetRow && typeof targetRow.scrollIntoView === 'function') {
      targetRow.scrollIntoView({ block: 'center' });
    }
  }, [fileContent?.text, hlStart, target.mode]);

  const displayName =
    target.mode === 'cite' ? target.def.title || baseOf(filePath) : baseOf(filePath) || filePath;
  const resolvedPath = fileContent?.path || filePath;
  const rangeLabel =
    hlStart !== undefined
      ? hlEnd && hlEnd !== hlStart
        ? `L${hlStart}–L${hlEnd}`
        : `L${hlStart}`
      : '';

  const handleCopyPath = () => {
    if (!resolvedPath || !navigator.clipboard?.writeText) return;
    void navigator.clipboard.writeText(resolvedPath);
    setCopied(true);
    if (copyTimerRef.current !== null) clearTimeout(copyTimerRef.current);
    copyTimerRef.current = setTimeout(() => {
      setCopied(false);
      copyTimerRef.current = null;
    }, 1800);
  };

  const isMediaPreview =
    target.mode === 'file' &&
    mediaKind !== null &&
    !errorMsg &&
    fileContent !== null &&
    Boolean(resolvedPath);
  const isDocPreview =
    target.mode === 'file' &&
    !lineRange &&
    previewKind !== null &&
    typeof fileContent?.text === 'string';
  const isPreviewView = isMediaPreview || isDocPreview;

  const drawerStyle = useMemo<CSSProperties | undefined>(
    () =>
      widthPct != null
        ? ({ '--cite-drawer-w': `${widthPct}%` } as CSSProperties)
        : undefined,
    [widthPct]
  );

  return (
    <aside
      className="cite-drawer open"
      style={drawerStyle}
      data-testid="cite-preview-drawer"
      data-drawer-mode={target.mode}
      aria-label={t('workbench.citations.drawerAria')}
    >
      <div className="cite-drawer-head">
        <div className="cite-drawer-file">
          <FileText size={14} className="shrink-0 text-text-muted" />
          <div className="min-w-0 flex-1">
            <div className="cite-drawer-name" title={resolvedPath}>
              {displayName}
            </div>
            <div className="cite-drawer-sub" title={resolvedPath}>
              {withTilde(resolvedPath)}
              {rangeLabel ? `:${rangeLabel}` : ''}
            </div>
          </div>
        </div>
        <div className="cite-drawer-actions">
          {onToggleWide ? (
            <button
              type="button"
              className={`cite-drawer-btn${isWide ? ' is-active' : ''}`}
              data-testid="cite-width-toggle"
              title={
                isWide
                  ? t('workbench.citations.standardWidthHint')
                  : t('workbench.citations.widenHint')
              }
              onClick={onToggleWide}
            >
              {isWide
                ? t('workbench.citations.standardWidth')
                : t('workbench.citations.widen')}
            </button>
          ) : null}
          <button
            type="button"
            className="cite-drawer-btn"
            data-testid="cite-drawer-copy"
            title={t('workbench.citations.copyPath')}
            onClick={handleCopyPath}
          >
            {copied ? <Check size={12} /> : <Copy size={12} />}
          </button>
          <button
            type="button"
            className="cite-drawer-btn"
            data-testid="cite-drawer-reveal"
            title={t('workbench.citations.revealFolder')}
            onClick={() => onReveal(resolvedPath)}
          >
            <FolderOpen size={12} />
          </button>
          <button
            type="button"
            className="cite-drawer-btn"
            data-testid="cite-drawer-expand"
            title={t('workbench.citations.openModal')}
            onClick={() => onOpenFullViewer(resolvedPath, lineAnchor)}
          >
            <Maximize2 size={12} />
          </button>
          <button
            type="button"
            className="cite-drawer-btn"
            data-testid="close-cite-drawer-btn"
            title={t('workbench.citations.closeDrawerHint')}
            aria-label={t('workbench.citations.closeDrawer')}
            onClick={onClose}
          >
            <X size={13} />
          </button>
        </div>
      </div>

      {target.mode === 'file' ? (
        <div
          className="cite-drawer-banner file-mode"
          data-testid="cite-drawer-banner"
        >
          <span>{t('workbench.citations.fileBanner')}</span>
          <span className="font-semibold">{t('workbench.citations.fullPreview')}</span>
        </div>
      ) : (
        <div
          className="cite-drawer-banner"
          data-testid="cite-drawer-banner"
        >
          <span>
            {rangeLabel
              ? t('workbench.citations.citeBanner', {
                  label: target.def.label,
                  range: rangeLabel,
                })
              : t('workbench.citations.citeBannerNoLine', {
                  label: target.def.label,
                })}
          </span>
          <span className="font-mono text-[10px] opacity-80">[{target.def.label}]</span>
        </div>
      )}

      <div
        className={`cite-drawer-body${isPreviewView ? ' is-preview' : ''}`}
        ref={bodyRef}
      >
        {loading ? (
          <div className="px-4 py-6 text-[12px] text-text-muted">
            {t('workbench.citations.loading')}
          </div>
        ) : errorMsg ? (
          <div
            className="px-4 py-6 text-[12px] leading-[1.6] text-text-muted"
            data-testid="cite-drawer-error"
          >
            {errorMsg}
          </div>
        ) : isMediaPreview ? (
          mediaKind === 'image' ? (
            <div
              data-testid="cite-drawer-media-preview"
              className="flex h-full items-center justify-center overflow-auto bg-bg-base p-4"
            >
              <img
                data-testid="cite-drawer-image-preview"
                src={fileRawUrl(resolvedPath)}
                alt={displayName}
                className="max-h-full max-w-full rounded-[6px] object-contain"
              />
            </div>
          ) : mediaKind === 'video' ? (
            <div
              data-testid="cite-drawer-media-preview"
              className="flex h-full items-center justify-center bg-bg-base p-4"
            >
              <video
                src={fileRawUrl(resolvedPath)}
                controls
                className="max-h-full max-w-full"
              />
            </div>
          ) : mediaKind === 'audio' ? (
            <div
              data-testid="cite-drawer-media-preview"
              className="flex h-full items-center justify-center bg-bg-base p-4"
            >
              <audio
                src={fileRawUrl(resolvedPath)}
                controls
                className="w-[min(360px,100%)]"
              />
            </div>
          ) : (
            <iframe
              data-testid="cite-drawer-pdf-preview"
              title={displayName}
              src={fileRawUrl(resolvedPath)}
              className="h-full w-full border-0 bg-bg-base"
            />
          )
        ) : isDocPreview ? (
          previewKind === 'markdown' ? (
            <div
              data-testid="cite-drawer-md-preview"
              className="cite-md-doc"
            >
              <MarkdownContent content={fileContent?.text ?? ''} />
            </div>
          ) : (
            <iframe
              data-testid="cite-drawer-html-preview"
              title={displayName}
              srcDoc={fileContent?.text ?? ''}
              sandbox="allow-scripts allow-same-origin"
              className="h-full min-h-[420px] w-full border-0 bg-white"
            />
          )
        ) : lines.length > 0 ? (
          <div className="cite-code">
            {lines.map((lineText, idx) => {
              const lineNo = idx + 1;
              const isHighlighted =
                target.mode === 'cite' &&
                hlStart !== undefined &&
                lineNo >= hlStart &&
                lineNo <= (hlEnd ?? hlStart);
              return (
                <div
                  key={lineNo}
                  data-line={lineNo}
                  data-highlighted={isHighlighted ? 'true' : undefined}
                  className={`cite-code-line${isHighlighted ? ' hl' : ''}`}
                >
                  <span className="cite-ln">{lineNo}</span>
                  <span className="cite-lt">{lineText || ' '}</span>
                </div>
              );
            })}
          </div>
        ) : (
          <div className="px-4 py-6 text-[12px] text-text-muted">
            {t('workbench.citations.emptyFile')}
          </div>
        )}
      </div>
    </aside>
  );
}
