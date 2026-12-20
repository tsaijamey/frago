/**
 * TextQuote — 用户通过 Quote 引用到输入框与会话消息中的「成对引用—批注卡」组件。
 *
 * 严格对齐唯一权威主原型（`#sessions/paired-quotes`，方向 A）：
 * - 输入框端（`ComposerTextQuotes` / `TextQuote`）：
 *   1. 单条与多条引用均默认展开完整成对引用—批注卡（`.pq-card` + 内嵌 `.pq-note-row`），
 *      点「引用」后光标直接落进卡片专属批注区，确保对 quote 写的文字稳稳落在 quote 组件区域内；
 *   2. 单条时以 `.pq-tray.is-single` 去双层套框清爽呈现；多条时呈成对托盘（`.pq-tray`），
 *      顶栏展示条数、已批注进度、收起全部/展开全部与清空；
 *   3. 每张 `.pq-card` 内嵌专属批注输入区（`↳` + 自适应 `<textarea>`），支持单卡原地折叠（含批注预览胶囊）、
 *      点击展开完整引文、来源胶囊（暂存 / 文件:行号）、`Cmd/Ctrl+Enter` 发送、`Tab`/`Shift+Tab` 多卡焦点流转；
 *   4. 未传入 `onUpdateNote` 时保持轻量只读模式，确保共用输入盒的其余弹窗零回归。
 * - 会话气泡端（`TextQuoteBlocksView` / `SessionTextQuoteCard`）：
 *   1. 每组「引用 + 紧随专属批注」渲染为双层一体化圆角成对卡（`.pq-msg-pair`），上半层复用 `wb-ctx-focus-card`
 *      与 `wb-ctx-focus-quote` 契约并支持超长原文展开/收起，下半层以 `.pq-msg-note` 呈现 `↳` 与高视觉权重批注；
 *   2. 独立全局补充指令以 `.pq-msg-summary`（「总控指令」轻标签）独立呈现在底部；
 *   3. 100% 兼容历史旧堆叠格式（多条连续无批注引用 + 尾部单段正文）与既有历史消息。
 */

import { useCallback, useEffect, useMemo, useRef, useState, type KeyboardEvent } from 'react';
import { useTranslation } from 'react-i18next';
import { ChevronDown, ChevronRight, Quote, X } from 'lucide-react';
import {
  parseTextQuoteBlocks,
  type ComposerQuoteItem,
  type ParsedTextQuotes,
  type TextQuoteBlockItem,
  type TextQuoteSegment,
} from '@/utils/textQuoteBlocks';

export interface TextQuoteProps {
  id: string;
  text: string;
  note?: string;
  sourceMarkId?: string;
  sourceFile?: string;
  index?: number;
  total?: number;
  singleMinimal?: boolean;
  collapsed?: boolean;
  onToggleCollapse?: (id: string) => void;
  onExpandNote?: (id: string) => void;
  onUpdateNote?: (id: string, note: string) => void;
  onRemove?: (id: string) => void;
  onNoteKeyDown?: (e: KeyboardEvent<HTMLTextAreaElement>, idx: number) => void;
  noteInputRef?: (el: HTMLTextAreaElement | null) => void;
}

function autoSizeNoteTextarea(el: HTMLTextAreaElement | null) {
  if (!el) return;
  el.style.height = 'auto';
  const next = Math.min(84, Math.max(20, el.scrollHeight || 20));
  el.style.height = `${next}px`;
}

export function TextQuote({
  id,
  text,
  note = '',
  sourceMarkId,
  sourceFile,
  index = 1,
  total = 1,
  singleMinimal = false,
  collapsed = false,
  onToggleCollapse,
  onExpandNote,
  onUpdateNote,
  onRemove,
  onNoteKeyDown,
  noteInputRef,
}: TextQuoteProps) {
  const { t } = useTranslation();
  const [open, setOpen] = useState(false);
  const localTextareaRef = useRef<HTMLTextAreaElement | null>(null);

  const trimmed = text.trim();
  const oneLinePreview = trimmed.replace(/\s+/g, ' ');
  const charCount = Array.from(trimmed).length;
  const lineCount = trimmed ? trimmed.split(/\r?\n/).length : 0;
  const isPairedMode = Boolean(onUpdateNote);
  const trimmedNote = note.trim();
  const showNoteRow = isPairedMode && !singleMinimal && !collapsed;

  useEffect(() => {
    if (showNoteRow) {
      autoSizeNoteTextarea(localTextareaRef.current);
    }
  }, [note, showNoteRow]);

  const label =
    total > 1
      ? t('workbench.quote.cardLabelIndexed', {
          n: index,
          defaultValue: `引用 #${index}`,
        })
      : t('workbench.quote.cardLabel', { defaultValue: '引用' });

  const shortIndexLabel =
    total > 1 ? `#${index}` : t('workbench.quote.cardLabel', { defaultValue: '引用' });

  const countLabel =
    lineCount > 1
      ? t('workbench.quote.linesAndChars', {
          lines: lineCount,
          chars: charCount.toLocaleString(),
          defaultValue: `${lineCount} 行 · ${charCount.toLocaleString()} 字`,
        })
      : t('workbench.quote.charsOnly', {
          chars: charCount.toLocaleString(),
          defaultValue: `${charCount.toLocaleString()} 字`,
        });

  const handleSetRef = useCallback(
    (el: HTMLTextAreaElement | null) => {
      localTextareaRef.current = el;
      noteInputRef?.(el);
    },
    [noteInputRef]
  );

  // 未传入 onUpdateNote 时维持轻量只读形态（供 NewSessionModal / SelectionQuote 等场景零回归复用）
  if (!isPairedMode) {
    return (
      <div
        data-testid="text-quote"
        data-quote-id={id}
        data-quote-index={index}
        className="flex min-w-0 max-w-full flex-col rounded-[7px] border border-border-color bg-bg-subtle text-[11px] leading-[18px] text-text-secondary"
      >
        <div className="flex min-w-0 items-center gap-1.5 px-2 py-0.5">
          <span className="inline-flex shrink-0 items-center gap-1 font-mono font-medium text-text-primary">
            <Quote size={11} strokeWidth={2} className="shrink-0 text-text-muted" />
            <span>{label}</span>
          </span>
          <button
            type="button"
            data-testid="text-quote-toggle"
            aria-expanded={open}
            onClick={() => setOpen((v) => !v)}
            title={trimmed}
            className="flex min-w-0 flex-1 cursor-pointer items-center gap-1.5 border-0 bg-transparent p-0 text-left text-[11px] leading-[18px] text-text-muted transition-colors hover:text-text-primary"
          >
            <span data-testid="text-quote-preview" className="min-w-0 flex-1 truncate">
              {oneLinePreview}
            </span>
            <span
              data-testid="text-quote-count"
              className="shrink-0 font-mono text-[10px] tabular-nums text-text-dim"
            >
              {countLabel}
            </span>
            {open ? (
              <ChevronDown size={11} className="shrink-0 text-text-muted" />
            ) : (
              <ChevronRight size={11} className="shrink-0 text-text-muted" />
            )}
          </button>
          {onRemove ? (
            <button
              type="button"
              data-testid="text-quote-remove"
              aria-label={t('workbench.quote.remove', { defaultValue: '移除引用' })}
              title={t('workbench.quote.remove', { defaultValue: '移除引用' })}
              onClick={() => onRemove(id)}
              className="ml-0.5 flex h-4 w-4 shrink-0 items-center justify-center rounded-[4px] text-text-muted transition-colors hover:bg-bg-hover hover:text-text-primary"
            >
              <X size={11} />
            </button>
          ) : null}
        </div>
        {open ? (
          <div
            data-testid="text-quote-expanded"
            className="max-h-[140px] min-w-0 overflow-y-auto whitespace-pre-wrap break-words [overflow-wrap:anywhere] rounded-b-[6px] border-t border-border-color bg-bg-card px-2.5 py-1.5 font-sans text-[12px] leading-[1.6] text-text-primary"
          >
            {trimmed}
          </div>
        ) : null}
      </div>
    );
  }

  return (
    <div
      data-testid="text-quote"
      data-quote-id={id}
      data-quote-index={index}
      data-source-mark-id={sourceMarkId || ''}
      className={`pq-card border-border-color bg-bg-subtle${sourceMarkId ? ' from-stack' : ''}${singleMinimal ? ' is-minimal' : ''}${collapsed ? ' is-collapsed' : ''}`}
    >
      <div className="pq-head">
        <span className="pq-idx">
          <Quote size={10} strokeWidth={2} className="shrink-0 opacity-75" />
          <span>{shortIndexLabel}</span>
        </span>
        {sourceFile ? (
          <span
            className="pq-src is-file"
            data-testid="pq-source-file"
            title={t('workbench.quote.fromFileTitle', { defaultValue: '来自文档批注' })}
          >
            {sourceFile}
          </span>
        ) : sourceMarkId ? (
          <span
            className="pq-src"
            data-testid="pq-source-stack"
            title={t('workbench.quote.fromStackTitle', { defaultValue: '来自暂存轨，双向同步' })}
          >
            {t('workbench.quote.fromStack', { defaultValue: '暂存' })}
          </span>
        ) : null}
        <button
          type="button"
          data-testid="text-quote-toggle"
          aria-expanded={open}
          onClick={() => {
            setOpen((v) => {
              const next = !v;
              if (next && collapsed && onToggleCollapse) {
                onToggleCollapse(id);
              }
              return next;
            });
          }}
          title={trimmed}
          className="pq-txt-btn"
        >
          <span data-testid="text-quote-preview" className="pq-txt">
            {oneLinePreview}
          </span>
          <span data-testid="text-quote-count" className="pq-meta">
            {countLabel}
          </span>
        </button>
        {collapsed ? (
          <span
            data-testid="pq-fold-preview"
            className={`pq-fold-preview${trimmedNote ? '' : ' is-empty'}`}
            title={trimmedNote || undefined}
          >
            <span className="pq-na" aria-hidden="true">
              ↳
            </span>
            <span className="truncate">
              {trimmedNote || t('workbench.quote.noNote', { defaultValue: '未填批注' })}
            </span>
          </span>
        ) : null}
        {singleMinimal && onExpandNote ? (
          <button
            type="button"
            data-testid="pq-expand-note-btn"
            className="pq-add-note"
            title={t('workbench.quote.addNoteTitle', {
              defaultValue: '为该引用添加专属批注（或直接在下方主框回复）',
            })}
            onClick={() => onExpandNote(id)}
          >
            {t('workbench.quote.addNote', { defaultValue: '+ 批注' })}
          </button>
        ) : null}
        {!singleMinimal && onToggleCollapse ? (
          <button
            type="button"
            data-testid="pq-card-fold"
            className="pq-act"
            aria-expanded={!collapsed}
            title={
              collapsed
                ? t('workbench.quote.unfoldCard', { defaultValue: '展开批注卡' })
                : t('workbench.quote.foldCard', { defaultValue: '折叠批注卡' })
            }
            onClick={() => {
              if (!collapsed) setOpen(false);
              onToggleCollapse(id);
            }}
          >
            {collapsed ? <ChevronRight size={11} /> : <ChevronDown size={11} />}
          </button>
        ) : (
          <button
            type="button"
            className="pq-act"
            aria-expanded={open}
            title={
              open
                ? t('workbench.quote.collapse', { defaultValue: '收起全文' })
                : t('workbench.quote.expand', { defaultValue: '展开全文' })
            }
            onClick={() => setOpen((v) => !v)}
          >
            {open ? <ChevronDown size={11} /> : <ChevronRight size={11} />}
          </button>
        )}
        {onRemove ? (
          <button
            type="button"
            data-testid="text-quote-remove"
            aria-label={t('workbench.quote.remove', { defaultValue: '移除引用' })}
            title={t('workbench.quote.remove', { defaultValue: '移除引用' })}
            onClick={() => onRemove(id)}
            className="pq-act"
          >
            <X size={11} />
          </button>
        ) : null}
      </div>
      {!collapsed && open ? (
        <div data-testid="text-quote-expanded" className="pq-full">
          {trimmed}
        </div>
      ) : null}
      {showNoteRow ? (
        <div
          data-testid="pq-note-row"
          className={`pq-note-row${trimmedNote ? ' has-val' : ''}`}
        >
          <span className="pq-note-arrow" aria-hidden="true">
            ↳
          </span>
          <textarea
            ref={handleSetRef}
            rows={1}
            data-testid="pq-note-input"
            data-pq-note-id={id}
            value={note}
            onChange={(e) => {
              onUpdateNote?.(id, e.target.value);
              autoSizeNoteTextarea(e.currentTarget);
            }}
            onKeyDown={(e) => onNoteKeyDown?.(e, index - 1)}
            placeholder={t('workbench.quote.notePlaceholder', {
              label: shortIndexLabel,
              defaultValue: `针对 ${shortIndexLabel} 写批注（可留空 · Enter 换行 · Tab 切下一条）`,
            })}
            className="pq-note-ta"
          />
        </div>
      ) : null}
    </div>
  );
}

export function ComposerTextQuotes({
  quotes,
  onRemove,
  onUpdateNote,
  onClearAll,
  onSubmit,
  onCancel,
  onFocusMainInput,
  focusQuoteId,
  idPrefix = 'composer',
}: {
  quotes: ComposerQuoteItem[];
  onRemove?: (id: string) => void;
  onUpdateNote?: (id: string, note: string) => void;
  onClearAll?: () => void;
  onSubmit?: () => void;
  onCancel?: () => void;
  onFocusMainInput?: () => void;
  focusQuoteId?: { id: string; seq: number } | null;
  idPrefix?: string;
}) {
  const { t } = useTranslation();
  const [trayCollapsed, setTrayCollapsed] = useState(false);
  const [collapsedCardIds, setCollapsedCardIds] = useState<Record<string, boolean>>({});
  const noteInputRefs = useRef<Map<string, HTMLTextAreaElement>>(new Map());
  const pendingFocusIdRef = useRef<string | null>(null);

  // 引用清空时自动复位托盘折叠与卡片折叠态
  useEffect(() => {
    if (quotes.length === 0) {
      setTrayCollapsed(false);
      setCollapsedCardIds({});
    }
  }, [quotes.length]);

  // 外部要求聚焦某张引用卡的批注位时：展开托盘、展开该卡，并在渲染后聚焦
  useEffect(() => {
    if (!focusQuoteId?.id) return;
    setTrayCollapsed(false);
    setCollapsedCardIds((prev) => ({ ...prev, [focusQuoteId.id]: false }));
    pendingFocusIdRef.current = focusQuoteId.id;
  }, [focusQuoteId]);

  useEffect(() => {
    const targetId = pendingFocusIdRef.current;
    if (!targetId) return;
    const el = noteInputRefs.current.get(targetId);
    if (el) {
      pendingFocusIdRef.current = null;
      el.focus();
      el.setSelectionRange(el.value.length, el.value.length);
      autoSizeNoteTextarea(el);
    }
  });

  const handleToggleCardCollapse = useCallback((id: string) => {
    setCollapsedCardIds((prev) => ({ ...prev, [id]: !prev[id] }));
  }, []);

  const handleExpandNote = useCallback((id: string) => {
    setTrayCollapsed(false);
    setCollapsedCardIds((prev) => ({ ...prev, [id]: false }));
    pendingFocusIdRef.current = id;
  }, []);

  const handleNoteKeyDown = useCallback(
    (e: KeyboardEvent<HTMLTextAreaElement>, idx: number) => {
      if (e.nativeEvent.isComposing) return;
      if (e.key === 'Escape' && onCancel) {
        e.preventDefault();
        onCancel();
        return;
      }
      if ((e.metaKey || e.ctrlKey) && e.key === 'Enter' && onSubmit) {
        e.preventDefault();
        onSubmit();
        return;
      }
      const focusable = quotes
        .map((q) => noteInputRefs.current.get(q.id))
        .filter((el): el is HTMLTextAreaElement => Boolean(el));
      const curPos = focusable.indexOf(e.currentTarget);
      const effectivePos = curPos >= 0 ? curPos : idx;

      if ((e.key === 'Tab' && !e.shiftKey) || (e.altKey && e.key === 'ArrowDown')) {
        e.preventDefault();
        const nextEl = focusable[effectivePos + 1];
        if (nextEl) {
          nextEl.focus();
          nextEl.setSelectionRange(nextEl.value.length, nextEl.value.length);
        } else {
          onFocusMainInput?.();
        }
        return;
      }
      if ((e.key === 'Tab' && e.shiftKey) || (e.altKey && e.key === 'ArrowUp')) {
        const prevEl = focusable[effectivePos - 1];
        if (prevEl) {
          e.preventDefault();
          prevEl.focus();
          prevEl.setSelectionRange(prevEl.value.length, prevEl.value.length);
        }
      }
    },
    [quotes, onCancel, onSubmit, onFocusMainInput]
  );

  if (!quotes.length) return null;

  // 非成对模式（未传 onUpdateNote）：保持原有轻量胶囊列表
  if (!onUpdateNote) {
    return (
      <div
        data-testid={`${idPrefix}-quotes`}
        data-has-quotes="yes"
        className="mb-1.5 flex min-w-0 flex-col gap-1.5"
      >
        {quotes.map((q, idx) => (
          <TextQuote
            key={q.id}
            id={q.id}
            text={q.text}
            index={idx + 1}
            total={quotes.length}
            onRemove={onRemove}
          />
        ))}
      </div>
    );
  }

  const isSingle = quotes.length === 1;
  const isTrayCollapsed = !isSingle && trayCollapsed;
  const notedCount = quotes.filter((q) => Boolean(String(q.note || '').trim())).length;

  if (isTrayCollapsed) {
    return (
      <div
        data-testid="paired-quotes-tray"
        data-has-quotes="yes"
        className="pq-tray is-collapsed"
      >
        <div className="pq-tray-hd" data-testid="paired-quotes-hint">
          <span className="pq-tray-hd-l">
            <span>
              {t('workbench.quote.pairedTitle', {
                count: quotes.length,
                defaultValue: `成对引用 · ${quotes.length} 条`,
              })}
            </span>
            <span>
              {t('workbench.quote.pairedNotedCompact', {
                noted: notedCount,
                total: quotes.length,
                defaultValue: `（已批注 ${notedCount}/${quotes.length}）`,
              })}
            </span>
          </span>
          <div className="pq-tray-pills">
            {quotes.slice(0, 3).map((q, idx) => {
              const preview = String(q.note || '').trim() || q.text.trim().replace(/\s+/g, ' ');
              return (
                <span key={q.id} className="pq-tray-pill" title={preview}>
                  <b>#{idx + 1}</b>
                  <span className="pq-tp-note">{preview}</span>
                </span>
              );
            })}
          </div>
          <span className="pq-tray-hd-r">
            <button
              type="button"
              data-testid="pq-tray-toggle"
              className="pq-tray-hd-btn"
              onClick={() => setTrayCollapsed(false)}
            >
              {t('workbench.quote.trayExpand', { defaultValue: '展开全部' })}
            </button>
            {onClearAll ? (
              <button
                type="button"
                data-testid="pq-clear-all"
                className="pq-tray-clear"
                onClick={onClearAll}
              >
                {t('workbench.quote.clearAll', { defaultValue: '清空' })}
              </button>
            ) : null}
          </span>
        </div>
      </div>
    );
  }

  return (
    <div
      data-testid="paired-quotes-tray"
      data-has-quotes="yes"
      className={`pq-tray${isSingle ? ' is-single' : ''}`}
    >
      {!isSingle ? (
        <div className="pq-tray-hd" data-testid="paired-quotes-hint">
          <span className="pq-tray-hd-l">
            <span>
              {t('workbench.quote.pairedTitle', {
                count: quotes.length,
                defaultValue: `成对引用 · ${quotes.length} 条`,
              })}
            </span>
            <span>
              {t('workbench.quote.pairedNoted', {
                noted: notedCount,
                total: quotes.length,
                defaultValue: `（已批注 ${notedCount}/${quotes.length} · 原地可折叠）`,
              })}
            </span>
          </span>
          <span className="pq-tray-hd-r">
            <button
              type="button"
              data-testid="pq-tray-toggle"
              className="pq-tray-hd-btn"
              onClick={() => setTrayCollapsed(true)}
            >
              {t('workbench.quote.trayCollapse', { defaultValue: '收起全部' })}
            </button>
            {onClearAll ? (
              <button
                type="button"
                data-testid="pq-clear-all"
                className="pq-tray-clear"
                onClick={onClearAll}
              >
                {t('workbench.quote.clearAll', { defaultValue: '清空' })}
              </button>
            ) : null}
          </span>
        </div>
      ) : null}
      <div
        data-testid={`${idPrefix}-quotes`}
        data-has-quotes="yes"
        className="cbox-quotes is-paired"
      >
        {quotes.map((q, idx) => (
          <TextQuote
            key={q.id}
            id={q.id}
            text={q.text}
            note={q.note ?? ''}
            sourceMarkId={q.sourceMarkId}
            sourceFile={q.sourceFile}
            index={idx + 1}
            total={quotes.length}
            singleMinimal={false}
            collapsed={Boolean(collapsedCardIds[q.id])}
            onToggleCollapse={handleToggleCardCollapse}
            onExpandNote={handleExpandNote}
            onUpdateNote={onUpdateNote}
            onRemove={onRemove}
            onNoteKeyDown={handleNoteKeyDown}
            noteInputRef={(el) => {
              if (el) {
                noteInputRefs.current.set(q.id, el);
              } else {
                noteInputRefs.current.delete(q.id);
              }
            }}
          />
        ))}
      </div>
    </div>
  );
}

export function SessionTextQuoteCard({
  item,
  total = 1,
}: {
  item: TextQuoteBlockItem;
  total?: number;
}) {
  const { t } = useTranslation();
  const isCollapsible = item.lineCount > 3 || item.charCount > 180;
  const [open, setOpen] = useState(false);

  const label =
    total > 1
      ? t('workbench.quote.cardLabelIndexed', {
          n: item.index,
          defaultValue: `引用 #${item.index}`,
        })
      : t('workbench.quote.cardLabel', { defaultValue: '引用' });

  const countLabel =
    item.lineCount > 1
      ? t('workbench.quote.linesAndChars', {
          lines: item.lineCount,
          chars: item.charCount.toLocaleString(),
          defaultValue: `${item.lineCount} 行 · ${item.charCount.toLocaleString()} 字`,
        })
      : t('workbench.quote.charsOnly', {
          chars: item.charCount.toLocaleString(),
          defaultValue: `${item.charCount.toLocaleString()} 字`,
        });

  return (
    <div
      data-testid="session-quote-card"
      data-quote-index={item.index}
      className="wb-ctx-focus-card"
    >
      <div className="wb-ctx-focus-head">
        <span className="wb-ctx-focus-kind inline-flex items-center gap-1">
          <Quote size={11} strokeWidth={2} className="shrink-0" />
          <span>{label}</span>
        </span>
        {item.sourceFile ? (
          <span className="pq-src is-file" data-testid="session-quote-source-file">
            {item.sourceFile}
          </span>
        ) : null}
        <span className="wb-ctx-page-count">{countLabel}</span>
        {isCollapsible ? (
          <button
            type="button"
            data-testid="session-quote-toggle"
            aria-expanded={open}
            onClick={() => setOpen((v) => !v)}
            className="wb-ctx-page-action ml-auto cursor-pointer border-0 bg-transparent p-0 hover:text-text-primary"
          >
            <span>
              {open
                ? t('workbench.quote.collapse', { defaultValue: '收起全文' })
                : t('workbench.quote.expand', { defaultValue: '展开全文' })}
            </span>
            {open ? <ChevronDown size={13} /> : <ChevronRight size={13} />}
          </button>
        ) : null}
      </div>
      <div data-testid="session-quote-body" className="wb-ctx-focus-quote">
        <div
          className={
            !open && isCollapsible
              ? 'line-clamp-3 overflow-hidden whitespace-pre-wrap break-words [overflow-wrap:anywhere] text-[13px] leading-[1.6] text-text-secondary'
              : 'whitespace-pre-wrap break-words [overflow-wrap:anywhere] text-[13px] leading-[1.6] text-text-primary'
          }
        >
          {item.text}
        </div>
      </div>
    </div>
  );
}

type BubbleRenderBlock =
  | { kind: 'pair'; item: TextQuoteBlockItem; note?: string }
  | { kind: 'prose'; text: string; isSummary: boolean };

function buildBubbleRenderBlocks(parsed: ParsedTextQuotes): BubbleRenderBlock[] {
  const pairedProseSegments = parsed.segments.filter(
    (s): s is Extract<TextQuoteSegment, { type: 'prose' }> =>
      s.type === 'prose' && s.pairedToQuoteIndex !== undefined
  );
  // 历史旧堆叠格式判定：多条连续引用 + 仅末尾最后一条后面有唯一一段 >>> 正文（且无 sourceFile）
  const isLegacyStacked =
    parsed.quotes.length > 1 &&
    pairedProseSegments.length === 1 &&
    pairedProseSegments[0].pairedToQuoteIndex === parsed.quotes[parsed.quotes.length - 1].index &&
    !parsed.quotes.some((q) => Boolean(q.sourceFile));

  const blocks: BubbleRenderBlock[] = [];
  let idx = 0;
  while (idx < parsed.segments.length) {
    const seg = parsed.segments[idx];
    if (seg.type === 'quote') {
      const next = parsed.segments[idx + 1];
      if (
        !isLegacyStacked &&
        next &&
        next.type === 'prose' &&
        next.pairedToQuoteIndex === seg.item.index
      ) {
        blocks.push({ kind: 'pair', item: seg.item, note: next.text });
        idx += 2;
        continue;
      }
      blocks.push({ kind: 'pair', item: seg.item });
      idx += 1;
      continue;
    }
    blocks.push({
      kind: 'prose',
      text: seg.text,
      isSummary: Boolean(seg.isSummary) && !isLegacyStacked,
    });
    idx += 1;
  }
  return blocks;
}

export function TextQuoteBlocksView({
  parsed: parsedProp,
  text,
  hideProse = false,
  proseTestId,
  proseClassName = 'text-scaled-prose min-w-0 max-w-full whitespace-pre-wrap break-words [overflow-wrap:anywhere] leading-[1.72] text-text-primary',
}: {
  parsed?: ParsedTextQuotes;
  text?: string;
  hideProse?: boolean;
  proseTestId?: string;
  proseClassName?: string;
}) {
  const { t } = useTranslation();
  const parsed = useMemo(
    () => parsedProp ?? (text ? parseTextQuoteBlocks(text) : null),
    [parsedProp, text]
  );
  if (!parsed || !parsed.hasQuotes) return null;
  const total = parsed.quotes.length;
  const blocks = buildBubbleRenderBlocks(parsed);
  const hasAnyPairedNote = blocks.some((b) => b.kind === 'pair' && Boolean(b.note));
  let firstProseAssigned = false;

  return (
    <div data-testid="session-quote-stack" className="pq-msg-flow flex min-w-0 flex-col gap-2">
      {blocks.map((block, idx) => {
        if (block.kind === 'pair') {
          const hasNote = Boolean(!hideProse && block.note);
          const noteTestId =
            hasNote && !firstProseAssigned && proseTestId ? proseTestId : 'paired-msg-note';
          if (hasNote && !firstProseAssigned && proseTestId) {
            firstProseAssigned = true;
          }
          return (
            <div
              key={`pair-${block.item.index}-${idx}`}
              data-testid="paired-msg-pair"
              className={`pq-msg-pair${hasNote ? '' : ' no-note'}`}
            >
              <SessionTextQuoteCard item={block.item} total={total} />
              {hasNote ? (
                <div data-testid={noteTestId} className="pq-msg-note">
                  <span className="pq-na" aria-hidden="true">
                    ↳
                  </span>
                  <span className="min-w-0 flex-1">{block.note}</span>
                </div>
              ) : null}
            </div>
          );
        }

        if (hideProse) return null;
        const testId = !firstProseAssigned && proseTestId ? proseTestId : undefined;
        firstProseAssigned = true;

        if (block.isSummary && hasAnyPairedNote) {
          return (
            <div
              key={`summary-${idx}`}
              data-testid={testId ?? 'paired-msg-summary'}
              className="pq-msg-summary"
            >
              <span className="pq-msg-sum-lbl">
                {t('workbench.quote.summaryLabel', { defaultValue: '总控指令' })}
              </span>
              <p className={proseClassName}>{block.text}</p>
            </div>
          );
        }

        return (
          <p key={`prose-${idx}`} data-testid={testId} className={proseClassName}>
            {block.text}
          </p>
        );
      })}
    </div>
  );
}

export default TextQuote;
