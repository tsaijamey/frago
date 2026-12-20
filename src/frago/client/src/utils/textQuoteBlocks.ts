/**
 * 解析、序列化与剥离会话及输入框中的文本引用块（Quote Blocks）。
 *
 * 引用块的纯文本传输契约（与 `Composer`、`StackPanel`、`workbench_branch.py`、`useFileAnnotations` 对齐）：
 * ```
 * """
 * <被引用的原文>
 * """
 * >>> <用户的追问或批注>
 * ```
 *
 * - 发送给后端与 Agent 时保持该纯文本语义格式，既不破坏大模型理解，也保持与 `quotesAboard` /
 *   `marksAboard` / `bringBack` 留痕机制的 100% 兼容；
 * - 在前端输入框（Composer / PromptComposerBox）与会话消息（RecordCard / SessionLaunchPanel）中
 *   解析并渲染为统一的特定引用卡片样式；
 * - 在会话标题、左栏摘要与 Progress Goal Anchor 中剥离裸 `"""` 与 `>>>` 标记，避免长引用撑乱标题。
 */

export interface ComposerQuoteItem {
  id: string;
  text: string;
  /** 该条引用的专属批注/说明，序列化时紧随该引用块输出 `>>> <note>`。 */
  note?: string;
  /** 来源暂存标注编号：存在时与滚动条暂存轨双向绑定（移除引用卡片自动退回未处理态）。 */
  sourceMarkId?: string;
  /** 来源文件与行号标识（如 `~/a.py:L1-L4`），用于文档批注打包回填展示来源胶囊。 */
  sourceFile?: string;
}

export interface TextQuoteBlockItem {
  /** 引用序号（从 1 开始）。 */
  index: number;
  /** 引用原文正文。 */
  text: string;
  /** 字符数（按 Unicode 码点计）。 */
  charCount: number;
  /** 行数。 */
  lineCount: number;
  /** 来源文件与行号标识（若从文档批注定位行提取到）。 */
  sourceFile?: string;
}

export type TextQuoteSegment =
  | { type: 'quote'; item: TextQuoteBlockItem }
  | {
      type: 'prose';
      text: string;
      /** 若该段正文由 `>>> ` 引导紧随某条引用，记录对应引用的 1-based 序号。 */
      pairedToQuoteIndex?: number;
      /** 是否属于与单条引用空行隔离的独立/全局补充说明。 */
      isSummary?: boolean;
    };

export interface ParsedTextQuotes {
  hasQuotes: boolean;
  quotes: TextQuoteBlockItem[];
  segments: TextQuoteSegment[];
  /** 剥离全部 `""" ... """` 引用块与 `>>>` 引导符后的纯用户发言文本。 */
  userPrompt: string;
}

export interface ExtractedPairedQuote {
  text: string;
  note?: string;
  sourceFile?: string;
}

export interface ExtractedPairedDraft {
  hasQuotes: boolean;
  quotes: ExtractedPairedQuote[];
  /** 不归属任何单条引用的前导说明或全局补充指令（保留在底部主输入框）。 */
  summary: string;
}

const FENCE_RE = /^\s*(`{3,}|~{3,})/;
const QUOTE_DELIM_RE = /^\s*"""\s*$/;
const REPLY_PREFIX_RE = /^\s*>>>(?:\s?(.*))?$/;
const COLLAPSED_INLINE_QUOTE_RE = /^\s*"""[^\r\n]+?"""/;
const PACKED_FILE_LOC_RE = /^\s*\d+\.\s+`([^`\r\n]+)`\s*$/;

/**
 * 清理单条引用批注正文：
 * - 去掉首尾空白与误写的前导 `>>> `；
 * - 对批注内部单独成行的裸 `"""` 做转义防护，避免解析时被误切为新引用定界符；
 * - 若批注内部包含空行，将空行写成 `>>>` 占位，保证与「批注和全局指令之间的空行」严格区分。
 */
function formatPairedNoteLines(rawNote: string): string {
  const cleaned = rawNote.trim().replace(/^>>>\s*/, '');
  if (!cleaned) return '';
  const lines = cleaned.split(/\r?\n/).map((line) => {
    if (QUOTE_DELIM_RE.test(line)) {
      return line.replace('"""', '\\"\\"\\"');
    }
    return line;
  });
  const hasBlankLine = lines.some((l) => l.trim() === '');
  if (!hasBlankLine) {
    return `>>> ${lines.join('\n')}`;
  }
  return lines
    .map((line, idx) => {
      if (idx === 0) return `>>> ${line}`;
      if (line.trim() === '') return '>>>';
      return line;
    })
    .join('\n');
}

/**
 * 将输入框内挂载的引用列表与用户输入的正文序列化为标准纯文本引用格式：
 * - 当所有卡片均无专属 `note` 时，保持与历史格式 100% 字节一致（`${blocks}\n>>> ${user}`）；
 * - 当至少一条卡片存在专属 `note` 时，严格按「引用 #1 → 批注 #1 → 引用 #2 → 批注 #2 → 全局补充指令」
 *   交错序列化，全局补充指令以空行隔离在末尾，避免模型与气泡解析错位。
 */
export function serializeQuotesWithPrompt(
  quotes: ReadonlyArray<{ id?: string; text: string; note?: string; sourceFile?: string }>,
  userText: string
): string {
  const validQuotes = quotes
    .map((q) => ({
      text: q.text.trim(),
      note: (q.note ?? '').trim().replace(/^>>>\s*/, ''),
      sourceFile: q.sourceFile?.trim() || undefined,
    }))
    .filter((q) => q.text.length > 0);
  if (validQuotes.length === 0) {
    return userText.trim();
  }

  const trimmedUser = userText.trim().replace(/^>>>\s*/, '');
  const hasAnyNote = validQuotes.some((q) => q.note.length > 0);

  if (!hasAnyNote) {
    const blocks = validQuotes.map((q) => `"""\n${q.text}\n"""`).join('\n');
    return trimmedUser ? `${blocks}\n>>> ${trimmedUser}` : `${blocks}\n>>> `;
  }

  const parts = validQuotes.map((q) => {
    const quoteBlock = `"""\n${q.text}\n"""`;
    if (!q.note) return quoteBlock;
    return `${quoteBlock}\n${formatPairedNoteLines(q.note)}`;
  });

  const body = parts.join('\n');
  if (!trimmedUser) {
    return body;
  }
  return `${body}\n\n${trimmedUser}`;
}

/**
 * 解析一条用户消息中的 `""" ... """` 引用块与 `>>>` 追问文本。
 * 自动跳过 Markdown 代码围栏（``` / ~~~）内部的 `"""`（如 Python docstring），防止误判。
 * 同时保留每段 `prose` 与对应引用的成对归属关系（`pairedToQuoteIndex`）及文档批注定位来源（`sourceFile`）。
 */
export function parseTextQuoteBlocks(rawText: string): ParsedTextQuotes {
  const src = rawText ?? '';
  if (!src.includes('"""')) {
    return {
      hasQuotes: false,
      quotes: [],
      segments: src.trim() ? [{ type: 'prose', text: src }] : [],
      userPrompt: src,
    };
  }

  const lines = src.split(/\r?\n/);
  const quotes: TextQuoteBlockItem[] = [];
  const segments: TextQuoteSegment[] = [];
  let proseLines: string[] = [];
  let prosePairedQuoteIndex: number | undefined = undefined;
  let proseIsSummary = false;
  let activeFence: string | null = null;
  let hadEmptyQuoteBlock = false;

  const flushProse = () => {
    if (proseLines.length === 0) {
      prosePairedQuoteIndex = undefined;
      proseIsSummary = false;
      return;
    }
    const joined = proseLines.join('\n').trim();
    const pairedIdx = prosePairedQuoteIndex;
    const isSum = proseIsSummary;
    proseLines = [];
    prosePairedQuoteIndex = undefined;
    proseIsSummary = false;
    if (joined) {
      segments.push({
        type: 'prose',
        text: joined,
        ...(pairedIdx !== undefined ? { pairedToQuoteIndex: pairedIdx } : {}),
        ...(isSum ? { isSummary: true } : {}),
      });
    }
  };

  let i = 0;
  while (i < lines.length) {
    const line = lines[i];
    const fenceMatch = FENCE_RE.exec(line);
    if (fenceMatch) {
      const marker = fenceMatch[1];
      if (!activeFence) {
        activeFence = marker[0];
      } else if (marker[0] === activeFence) {
        activeFence = null;
      }
      proseLines.push(line);
      i += 1;
      continue;
    }

    if (!activeFence && QUOTE_DELIM_RE.test(line)) {
      let closeIdx = -1;
      for (let j = i + 1; j < lines.length; j += 1) {
        if (QUOTE_DELIM_RE.test(lines[j])) {
          closeIdx = j;
          break;
        }
      }
      if (closeIdx !== -1) {
        const quoteBody = lines
          .slice(i + 1, closeIdx)
          .join('\n')
          .trim();
        if (quoteBody) {
          // 若紧邻该引用块的最后一行是文档批注定位头（如 `1. \`~/a.py:L1\``），提取为 sourceFile 并从前序正文剥离
          let extractedSourceFile: string | undefined;
          while (proseLines.length > 0 && proseLines[proseLines.length - 1].trim() === '') {
            proseLines.pop();
          }
          if (proseLines.length > 0) {
            const locMatch = PACKED_FILE_LOC_RE.exec(proseLines[proseLines.length - 1]);
            if (locMatch) {
              extractedSourceFile = locMatch[1].trim();
              proseLines.pop();
            }
          }

          flushProse();
          const item: TextQuoteBlockItem = {
            index: quotes.length + 1,
            text: quoteBody,
            charCount: Array.from(quoteBody).length,
            lineCount: quoteBody.split(/\r?\n/).length,
            ...(extractedSourceFile ? { sourceFile: extractedSourceFile } : {}),
          };
          quotes.push(item);
          segments.push({ type: 'quote', item });

          i = closeIdx + 1;
          let matchedReplyPrefix = false;
          while (i < lines.length) {
            const replyMatch = REPLY_PREFIX_RE.exec(lines[i]);
            if (!replyMatch) break;
            matchedReplyPrefix = true;
            const afterArrow = replyMatch[1] ?? '';
            proseLines.push(afterArrow);
            i += 1;
          }
          if (matchedReplyPrefix) {
            prosePairedQuoteIndex = item.index;
          }
          continue;
        } else {
          hadEmptyQuoteBlock = true;
          i = closeIdx + 1;
          while (i < lines.length) {
            const replyMatch = REPLY_PREFIX_RE.exec(lines[i]);
            if (!replyMatch) break;
            const afterArrow = replyMatch[1] ?? '';
            if (afterArrow.trim()) {
              proseLines.push(afterArrow);
            }
            i += 1;
          }
          continue;
        }
      }
    }

    // 处于某条引用的 `>>>` 批注收集态时，遇到裸空行则立即结算该条批注，后续正文归入独立/全局补充说明
    if (!activeFence && prosePairedQuoteIndex !== undefined && line.trim() === '') {
      flushProse();
      proseIsSummary = true;
      i += 1;
      continue;
    }

    // 处于某条引用的 `>>>` 批注收集态时，若紧接着是下一条文档批注定位头，也先结算当前批注
    if (!activeFence && prosePairedQuoteIndex !== undefined && PACKED_FILE_LOC_RE.test(line)) {
      flushProse();
      proseLines.push(line);
      i += 1;
      continue;
    }

    // 若刚闭合引用但未带 `>>>`，后续非空普通正文标记为全局补充说明
    if (!activeFence && prosePairedQuoteIndex === undefined && quotes.length > 0 && line.trim() !== '') {
      if (proseLines.length === 0) {
        proseIsSummary = true;
      }
    }

    proseLines.push(line);
    i += 1;
  }

  flushProse();

  if (quotes.length === 0) {
    if (hadEmptyQuoteBlock) {
      const cleanedPrompt = segments
        .filter((s): s is Extract<TextQuoteSegment, { type: 'prose' }> => s.type === 'prose')
        .map((s) => s.text)
        .join('\n\n')
        .trim();
      return {
        hasQuotes: false,
        quotes: [],
        segments: cleanedPrompt ? [{ type: 'prose', text: cleanedPrompt }] : [],
        userPrompt: cleanedPrompt,
      };
    }
    return {
      hasQuotes: false,
      quotes: [],
      segments: src.trim() ? [{ type: 'prose', text: src }] : [],
      userPrompt: src,
    };
  }

  const userPrompt = segments
    .filter((s): s is Extract<TextQuoteSegment, { type: 'prose' }> => s.type === 'prose')
    .map((s) => s.text)
    .join('\n\n')
    .trim();

  return {
    hasQuotes: true,
    quotes,
    segments,
    userPrompt,
  };
}

/**
 * 将含 `"""..."""` 引用块的原始文本（文档批注打包文本、手动粘贴文本等）按成对结构拆解为：
 * - 每条引用卡 `{ text, note?, sourceFile? }`
 * - 不归属任何单条引用的前导说明与全局尾注 `summary`（保留在底部主输入框）
 */
export function extractPairedQuotesFromText(rawText: string): ExtractedPairedDraft {
  const parsed = parseTextQuoteBlocks(rawText);
  if (!parsed.hasQuotes) {
    return {
      hasQuotes: false,
      quotes: [],
      summary: parsed.userPrompt,
    };
  }

  // 检测旧堆叠格式：多条引用连续出现且仅最后一条后有唯一一段 `>>> ` 正文（其余引用均无紧随批注）
  const pairedProseSegments = parsed.segments.filter(
    (s): s is Extract<TextQuoteSegment, { type: 'prose' }> =>
      s.type === 'prose' && s.pairedToQuoteIndex !== undefined
  );
  const isLegacyStacked =
    parsed.quotes.length > 1 &&
    pairedProseSegments.length === 1 &&
    pairedProseSegments[0].pairedToQuoteIndex === parsed.quotes[parsed.quotes.length - 1].index &&
    !parsed.quotes.some((q) => Boolean(q.sourceFile));

  const noteByQuoteIndex = new Map<number, string>();
  const summaryParts: string[] = [];

  for (const seg of parsed.segments) {
    if (seg.type !== 'prose') continue;
    if (seg.pairedToQuoteIndex !== undefined && !isLegacyStacked) {
      const prev = noteByQuoteIndex.get(seg.pairedToQuoteIndex);
      noteByQuoteIndex.set(
        seg.pairedToQuoteIndex,
        prev ? `${prev}\n\n${seg.text}` : seg.text
      );
    } else {
      summaryParts.push(seg.text);
    }
  }

  const extractedQuotes: ExtractedPairedQuote[] = parsed.quotes.map((q) => {
    const note = noteByQuoteIndex.get(q.index)?.trim();
    return {
      text: q.text,
      ...(note ? { note } : {}),
      ...(q.sourceFile ? { sourceFile: q.sourceFile } : {}),
    };
  });

  return {
    hasQuotes: true,
    quotes: extractedQuotes,
    summary: summaryParts.join('\n\n').trim(),
  };
}

/**
 * 剥离消息或标题中的 `""" ... """` 引用包裹与 `>>>` 引导符：
 * - 若存在用户追问正文（`userPrompt`），优先返回干净的用户追问正文；
 * - 若用户仅发送了引用而无追问文字，返回去除 `"""` 与 `>>>` 后的单行引用摘要；
 * - 兼容服务端生成会话标题时已将换行压平为空格的 `""" ... """ >>> ...` 形态。
 */
export function stripTextQuoteBlocks(rawText: string): string {
  const src = rawText ?? '';
  if (!src.includes('"""')) return src;

  const parsed = parseTextQuoteBlocks(src);
  if (parsed.hasQuotes) {
    if (parsed.userPrompt) return parsed.userPrompt;
    return parsed.quotes[0]?.text.replace(/\s+/g, ' ').trim() ?? '';
  }

  if (!src.includes('\n') && COLLAPSED_INLINE_QUOTE_RE.test(src)) {
    const withoutQuotes = src
      .replace(/"""[^\r\n]*?"""\s*(?:>>>\s*)?/g, ' ')
      .replace(/\s+/g, ' ')
      .trim();
    if (withoutQuotes) return withoutQuotes;
    const firstQuote = /"""([^\r\n]*?)"""/.exec(src)?.[1]?.replace(/\s+/g, ' ').trim();
    if (firstQuote) return firstQuote;
  }

  return src;
}
