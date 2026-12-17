/**
 * recipeOverlayBridge — 会话内配方留背影浮层的同源保护、脏态探测与出处提示词封装工具。
 *
 * 严格纯前端辅助（L1），零 L3 账本写入，零侵入配方自身 DOM。
 */

export const RECIPE_OVERLAY_FIRST_TIP_KEY = 'frago_ro_first_tip_seen_v1';
export const DIRTY_EDIT_WINDOW_MS = 5_000;

/**
 * 判定目标元素是否处于可编辑态（INPUT / TEXTAREA / SELECT / contenteditable）。
 * 用于避免焦点在配方富文本编辑区时劫持用户的 Cmd/Ctrl+V 粘贴插图或打字，并支撑脏态保护探测。
 */
export function isEditableElement(target: EventTarget | null): boolean {
  if (!target || typeof target !== 'object') return false;
  const el = target as {
    tagName?: string;
    isContentEditable?: boolean;
    getAttribute?: (name: string) => string | null;
    closest?: (selector: string) => unknown;
    nodeType?: number;
    parentElement?: EventTarget | null;
  };
  if (el.nodeType === 3 && el.parentElement) {
    return isEditableElement(el.parentElement);
  }
  const tag = typeof el.tagName === 'string' ? el.tagName.toUpperCase() : '';
  if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT') return true;
  if (el.isContentEditable === true) return true;
  if (typeof el.getAttribute === 'function') {
    const ce = el.getAttribute('contenteditable');
    if (ce === '' || ce === 'true' || ce === 'plaintext-only') return true;
  }
  if (typeof el.closest === 'function') {
    try {
      if (el.closest('[contenteditable="true"], [contenteditable=""], [contenteditable="plaintext-only"]')) {
        return true;
      }
    } catch {
      /* ignore selector failures in synthetic nodes */
    }
  }
  return false;
}

/**
 * 判定同源配方 iframe 当前是否处于用户编辑脏态：
 * - 当前焦点落在可编辑元素上，或
 * - 最近 5 秒内捕获过 input / compositionstart 编辑输入事件。
 */
export function isIframeDirty(
  doc: Document | null | undefined,
  lastEditAt: number,
  nowMs = Date.now(),
  windowMs = DIRTY_EDIT_WINDOW_MS
): boolean {
  if (lastEditAt > 0 && nowMs - lastEditAt <= windowMs) {
    return true;
  }
  if (!doc) return false;
  try {
    return isEditableElement(doc.activeElement);
  } catch {
    return false;
  }
}

export interface RecipeOverlayPromptParams {
  recipeName: string;
  slot?: string;
  pagePath?: string;
  resourceId?: string;
  anchorText?: string;
  quotes?: string[];
  imageCount?: number;
  userText: string;
}

/**
 * 组装发往当前会话代理的纯文本出处头 + 防盲覆盖提示 + 原文引用块 + 用户问题。
 * 四大内核（Claude Code / Codex / OpenCode / CoreAgent）均可直接阅读定位，零协议分叉。
 */
export function buildRecipeOverlayPrompt(params: RecipeOverlayPromptParams): string {
  const {
    recipeName,
    slot = 'default',
    pagePath,
    resourceId,
    anchorText,
    quotes = [],
    imageCount = 0,
    userText,
  } = params;

  const metaParts: string[] = [`recipe=#${recipeName}`, `slot=${slot}`];
  if (pagePath) metaParts.push(`path=${pagePath}`);
  if (resourceId) metaParts.push(`resource=${resourceId}`);
  if (anchorText) metaParts.push(`anchor=${anchorText}`);
  if (imageCount > 0) metaParts.push(`screenshots=${imageCount}`);
  if (quotes.length > 0) metaParts.push(`quotes=${quotes.length}`);

  const lines: string[] = [
    `[frago-recipe-overlay ${metaParts.join(' | ')}]`,
    '（提示：如需修改该配方数据，请先读取配方最新状态再执行增量修改，严禁盲目覆盖用户刚保存的内容。）',
  ];

  const cleanQuotes = quotes.map((q) => q.trim()).filter(Boolean);
  for (const q of cleanQuotes) {
    lines.push('"""');
    lines.push(q);
    lines.push('"""');
  }

  const trimmed = userText.trim();
  if (trimmed) {
    lines.push(trimmed);
  }

  return lines.join('\n');
}
