/**
 * PromptComposerBox — 工作台统一的提示词输入盒组件（Composer、NewSessionModal、SelectionQuote 共用）。
 *
 * 统一承载以下交互能力，避免多处重复维护或体验不一致：
 * 1. 行首或空白后敲 `/`（挑 skill）或 `@`（挑员工）触发统一的 `DirectiveMenu` 候选菜单
 *    （支持键盘上下移动、Enter/Tab 挑中、Esc 关闭）；
 * 2. 挑中的员工或 skill 转为输入框顶部的 `EmployeeQuote` / `SkillQuote`（共用 `DirectiveQuote`）圆角签，可逐个移除；
 * 3. 文本域随内容自动伸缩高度（`minLines` ~ `maxLines`），支持 `Cmd/Ctrl + Enter` 提交；
 * 4. 统一处理粘贴截图/文件（拦截二进制避免乱码落入文本框）、点击选文件、拖拽文件上传。
 */

import {
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  type ClipboardEvent,
  type KeyboardEvent,
  type MutableRefObject,
  type ReactNode,
} from 'react';
import { useTranslation } from 'react-i18next';
import { ArrowUp, Layers, Loader2, Paperclip, Plus, SendHorizontal } from 'lucide-react';
import { MAX_ATTACHMENTS } from '@/hooks/useAttachments';
import { useDataStore } from '@/stores/dataStore';
import type { EmployeeItem, RecipeItem, SkillItem } from '@/types/api';
import {
  extractPairedQuotesFromText,
  parseTextQuoteBlocks,
  type ComposerQuoteItem,
} from '@/utils/textQuoteBlocks';
import DirectiveMenu, {
  directiveQuery,
  filterEmployees,
  filterRecipes,
  filterSkills,
  mentionQuery,
  recipeQuery,
  slashQuery,
  type DirectiveMenuEntry,
} from './DirectiveMenu';
import { EmployeeQuote } from './EmployeeQuote';
import { RecipeQuote } from './RecipeQuote';
import { SkillQuote } from './SkillQuote';
import { ComposerTextQuotes } from './TextQuote';

const LINE_PX = 24;

export { directiveQuery, mentionQuery, recipeQuery, slashQuery };

/**
 * 从剪贴板事件数据中提取文件列表：优先读取 `files`，若为空则回退遍历 `items`（`kind === 'file'`），
 * 兼容不同浏览器/系统截图粘贴入剪贴板时的载体差异。
 */
export function extractClipboardFiles(
  data: Pick<DataTransfer, 'files' | 'items'> | null | undefined
): File[] {
  if (!data) return [];
  if (data.files && data.files.length > 0) {
    return Array.from(data.files);
  }
  if (data.items && data.items.length > 0) {
    const out: File[] = [];
    for (let i = 0; i < data.items.length; i += 1) {
      const item = data.items[i];
      if (item && item.kind === 'file') {
        const file = item.getAsFile?.() ?? null;
        if (file) out.push(file);
      }
    }
    return out;
  }
  return [];
}

export interface PromptComposerBoxProps {
  text: string;
  onChangeText: (value: string) => void;
  skills: SkillItem[];
  onAddSkill: (skill: SkillItem) => void;
  onRemoveSkill: (name: string) => void;
  employees?: EmployeeItem[];
  onAddEmployee?: (employee: EmployeeItem) => void;
  onRemoveEmployee?: (id: string) => void;
  employeesCatalog?: EmployeeItem[];
  /** 已挂载的 `#` 配方引用签（句中或纯脚本配方自动挂签随消息发给代理）。 */
  recipes?: RecipeItem[];
  onAddRecipe?: (recipe: RecipeItem) => void;
  onRemoveRecipe?: (name: string) => void;
  /** 空输入框选择带交互界面的配方时，直接原地展开留背影浮层而不发消息。 */
  onOpenRecipeOverlay?: (recipe: RecipeItem) => void;
  recipesCatalog?: RecipeItem[];
  quotes?: ComposerQuoteItem[];
  onAddQuote?: (
    quoteText: string,
    sourceMarkId?: string,
    options?: { note?: string; sourceFile?: string }
  ) => string | null | void;
  onUpdateQuoteNote?: (id: string, note: string) => void;
  onRemoveQuote?: (id: string) => void;
  onClearQuotes?: () => void;
  /** 外部新增或需要聚焦指定引用卡批注输入位时传入的信号。 */
  focusQuoteId?: { id: string; seq: number } | null;
  onAddFiles: (files: FileList | File[]) => void | Promise<void>;
  attachCount: number;
  canSubmit: boolean;
  submitting?: boolean;
  onSubmit: () => void | Promise<void>;
  /** 技能/员工菜单未打开时按 Esc 的回调（如浮窗内取消或收起）。 */
  onCancel?: () => void;
  autoFocus?: boolean;
  disabled?: boolean;
  placeholder?: string;
  /** 测试与无障碍标识前缀：详情输入区传 `'composer'`，新建会话传 `'new-session'`。 */
  idPrefix?: string;
  textareaId?: string;
  ariaLabelledBy?: string;
  minLines?: number;
  maxLines?: number;
  /** `/` 与 `@` 候选菜单弹出方向：底部栏传 `'above'`，新建会话中部卡片传 `'below'`。 */
  menuPlacement?: 'above' | 'below';
  /** 外部（如引用、批注打包填入）需要控制光标落点时传入。 */
  caretToRef?: MutableRefObject<number | null>;
  /** 框内顶部标题或提示插槽（如新建会话的标题行）。 */
  headerSlot?: ReactNode;
  /** 文本框上方横幅插槽（如文档批注打包提示条）。 */
  bannerSlot?: ReactNode;
  /** 文本框与底部操作栏之间的附件条插槽。 */
  attachmentSlot?: ReactNode;
  /** 附件按钮文案：不传时画紧凑 `+` 图标按钮，传入时画带文字的回形针按钮。 */
  attachButtonLabel?: string;
  /** 为 true 时附件按钮仅以纯回形针图标渲染（配 title + aria-label），用于 OS 2.0 精简弹窗。 */
  attachIconOnly?: boolean;
  /** 底部操作栏右侧（提交按钮左侧）的附加操作插槽。 */
  rightActionsSlot?: ReactNode;
  /** 状态徽标插槽（位于输入盒顶部、独立于 hasTopSlot，不影响 compact 胶囊折叠判定）。 */
  statusChipSlot?: ReactNode;
  /** 快捷键提示插槽（位于输入盒底部，不影响 compact 胶囊折叠判定）。 */
  kbdHintSlot?: ReactNode;
  /** 隐藏主提交按钮（例如运行中且空输入时仅保留右侧纯「停止」胶囊键）。 */
  hideSubmitButton?: boolean;
  /** 主提交按钮的英文/辅助副标（如 "Next Task"），在按钮内部随主标签展示。 */
  submitSubLabel?: string;
  /** 在 compact 胶囊态下也显示文字主按钮（用于「排队发送」/「发送」）。 */
  showSubmitTextInPill?: boolean;
  submitLabel: string;
  submittingLabel?: string;
  submitAriaLabel?: string;
  submitTestId?: string;
  className?: string;
  /**
   * 输入盒形态：
   * - 'hero'（默认）：舒展双层创作面板（新建会话、划选浮窗、启动员工沿用）
   * - 'compact'：渐进式变形条（会话详情页底部跟帖专属——空/单行无挂载时为单行胶囊，否则平滑展开）
   */
  variant?: 'hero' | 'compact';
  /**
   * 仅 compact 态有效：外部插槽（如 attachmentSlot / packedBanner）当前是否实际占用了可视内容。
   */
  hasExtraContent?: boolean;
  /** 将当前所处形态（是否已展开为多行创作态）通告给外层（如 Composer 用于切换按钮标签与 LineWalker 边距） */
  onExpandedChange?: (expanded: boolean) => void;
  /** compact 胶囊态下渲染在左侧 `+` 按钮上的补充行为或渲染扩展，默认复用 filePicker */
  renderLeftActions?: ReactNode;
  /** 顶部附着装饰（如 LineWalker），置于外框上沿且在圆角安全区内 */
  topEdgeOverlay?: ReactNode;
}

export default function PromptComposerBox({
  text,
  onChangeText,
  skills,
  onAddSkill,
  onRemoveSkill,
  employees = [],
  onAddEmployee,
  onRemoveEmployee,
  employeesCatalog,
  recipes = [],
  onAddRecipe,
  onRemoveRecipe,
  onOpenRecipeOverlay,
  recipesCatalog,
  quotes = [],
  onAddQuote,
  onUpdateQuoteNote,
  onRemoveQuote,
  onClearQuotes,
  focusQuoteId,
  onAddFiles,
  attachCount,
  canSubmit,
  submitting = false,
  onSubmit,
  onCancel,
  autoFocus = false,
  disabled = false,
  placeholder = '',
  idPrefix = 'composer',
  textareaId,
  ariaLabelledBy,
  minLines = 2,
  maxLines = 9,
  menuPlacement = 'above',
  caretToRef,
  headerSlot,
  bannerSlot,
  attachmentSlot,
  attachButtonLabel,
  attachIconOnly = false,
  rightActionsSlot,
  statusChipSlot,
  kbdHintSlot,
  hideSubmitButton = false,
  submitSubLabel,
  showSubmitTextInPill = false,
  submitLabel,
  submittingLabel,
  submitAriaLabel,
  submitTestId,
  className = '',
  variant = 'hero',
  hasExtraContent = false,
  onExpandedChange,
  renderLeftActions,
  topEdgeOverlay,
}: PromptComposerBoxProps) {
  const { t, i18n } = useTranslation();
  const box = useRef<HTMLTextAreaElement>(null);
  const internalCaretTo = useRef<number | null>(null);
  const caretTo = caretToRef ?? internalCaretTo;
  const filePicker = useRef<HTMLInputElement>(null);
  const plusMenuRef = useRef<HTMLDivElement>(null);
  const [plusMenuOpen, setPlusMenuOpen] = useState(false);
  const [focused, setFocused] = useState(autoFocus);
  const isComposingRef = useRef(false);
  const [imeTick, setImeTick] = useState(0);
  const [latchedExpanded, setLatchedExpanded] = useState(false);

  const supportsRecipes = Boolean(onOpenRecipeOverlay || onAddRecipe);
  const hasDirectives = employees.length > 0 || skills.length > 0 || recipes.length > 0;
  const hasQuotes = quotes.length > 0;
  const isCompact = variant === 'compact';
  const hasTopSlot = Boolean(headerSlot || hasDirectives || hasQuotes || bannerSlot);
  const forcedExpanded =
    !isCompact ||
    text.includes('\n') ||
    hasDirectives ||
    hasQuotes ||
    hasExtraContent ||
    hasTopSlot;
  const isExpanded = forcedExpanded || latchedExpanded;
  const isPill = isCompact && !isExpanded;

  const lastReportedExpandedRef = useRef<boolean | null>(null);
  useLayoutEffect(() => {
    if (lastReportedExpandedRef.current !== isExpanded) {
      lastReportedExpandedRef.current = isExpanded;
      onExpandedChange?.(isExpanded);
    }
  }, [isExpanded, onExpandedChange]);

  useEffect(() => {
    if (autoFocus) box.current?.focus();
  }, [autoFocus]);

  // ── 敲 `/` 挑 skill、敲 `@` 挑员工、敲 `#` 挑配方（统一走 DirectiveMenu） ──
  const allSkills = useDataStore((s) => s.skills);
  const loadSkills = useDataStore((s) => s.loadSkills);
  const storeEmployees = useDataStore((s) => s.employees);
  const loadEmployees = useDataStore((s) => s.loadEmployees);
  const storeRecipes = useDataStore((s) => s.recipes);
  const loadRecipes = useDataStore((s) => s.loadRecipes);

  const allEmployees = useMemo(
    () => (employeesCatalog && employeesCatalog.length > 0 ? employeesCatalog : storeEmployees),
    [employeesCatalog, storeEmployees]
  );

  const allRecipes = useMemo<RecipeItem[]>(() => {
    if (recipesCatalog && recipesCatalog.length > 0) return recipesCatalog;
    return storeRecipes.map((r) => ({
      name: r.name,
      title: r.title || {},
      folder: r.folder ?? null,
      description: r.description,
      category: r.category,
      icon: r.icon,
      tags: r.tags || [],
      path: r.path,
      source: r.source,
      runtime: r.runtime,
      has_page: Boolean(r.has_page),
    }));
  }, [recipesCatalog, storeRecipes]);

  const resolveRecipeTitle = useCallback(
    (item: RecipeItem): string | undefined => {
      const titles = item.title || {};
      const lang = (i18n.language || '').toLowerCase();
      const hit = lang.startsWith('zh')
        ? titles['zh-CN'] || titles.zh || titles.en
        : titles.en || titles['zh-CN'] || titles.zh;
      return hit && hit.trim() && hit.trim() !== item.name ? hit.trim() : undefined;
    },
    [i18n.language]
  );

  const [caret, setCaret] = useState(0);
  const [menuActive, setMenuActive] = useState(0);
  // Esc 关掉的是"这一个 `/`、`@` 或 `#`"：记下它的位置，光标还停在它后面就不再弹；换一个位置照弹。
  const [dismissedAt, setDismissedAt] = useState<string | null>(null);

  const rawDirective = focused && !disabled ? directiveQuery(text, caret) : null;
  const directive =
    rawDirective &&
    (rawDirective.trigger === '/' ||
      (rawDirective.trigger === '@' && Boolean(onAddEmployee)) ||
      (rawDirective.trigger === '#' && supportsRecipes))
      ? rawDirective
      : null;
  const directiveId = directive ? `${directive.trigger}:${directive.start}` : null;
  const menuOpen = directive !== null && directiveId !== dismissedAt;
  const menuQuery = directive?.query ?? '';

  const menuEntries = useMemo<DirectiveMenuEntry<SkillItem | EmployeeItem | RecipeItem>[]>(() => {
    if (!menuOpen || !directive) return [];
    if (directive.trigger === '/') {
      return filterSkills(allSkills, menuQuery).map((item) => ({
        key: item.name,
        trigger: '/',
        name: item.name,
        description: item.description,
        raw: item,
      }));
    }
    if (directive.trigger === '#') {
      return filterRecipes(allRecipes, menuQuery).map((item) => ({
        key: item.name,
        trigger: '#',
        name: item.name,
        title: resolveRecipeTitle(item),
        badge: item.has_page ? t('workbench.recipes.badgeUi') : t('workbench.recipes.badgeCli'),
        description: item.description,
        raw: item,
      }));
    }
    return filterEmployees(allEmployees, menuQuery).map((item) => ({
      key: item.member_post_id,
      trigger: '@',
      name: item.member_post_id,
      title: item.title,
      badge: item.agent_kernel,
      description: item.work_scope || item.description,
      raw: item,
    }));
  }, [menuOpen, directive, allSkills, allEmployees, allRecipes, menuQuery, resolveRecipeTitle, t]);

  useEffect(() => setMenuActive(0), [directive?.trigger, menuQuery]);

  const directiveGone = directive === null;
  useEffect(() => {
    if (directiveGone) setDismissedAt(null);
  }, [directiveGone]);

  const skillsWanted = menuOpen && directive?.trigger === '/' && allSkills.length === 0;
  useEffect(() => {
    if (skillsWanted) void loadSkills();
  }, [skillsWanted, loadSkills]);

  const employeesWanted =
    menuOpen &&
    directive?.trigger === '@' &&
    Boolean(onAddEmployee) &&
    allEmployees.length === 0;
  useEffect(() => {
    if (employeesWanted) void loadEmployees();
  }, [employeesWanted, loadEmployees]);

  const recipesWanted =
    menuOpen && directive?.trigger === '#' && supportsRecipes && allRecipes.length === 0;
  useEffect(() => {
    if (recipesWanted) void loadRecipes();
  }, [recipesWanted, loadRecipes]);

  useEffect(() => {
    if (!plusMenuOpen) return;
    const onDocPointerDown = (ev: MouseEvent) => {
      if (plusMenuRef.current && !plusMenuRef.current.contains(ev.target as Node)) {
        setPlusMenuOpen(false);
      }
    };
    const onDocKeyDown = (ev: globalThis.KeyboardEvent) => {
      if (ev.key === 'Escape') {
        setPlusMenuOpen(false);
      }
    };
    document.addEventListener('mousedown', onDocPointerDown);
    document.addEventListener('keydown', onDocKeyDown);
    return () => {
      document.removeEventListener('mousedown', onDocPointerDown);
      document.removeEventListener('keydown', onDocKeyDown);
    };
  }, [plusMenuOpen]);

  const triggerRecipeDirective = useCallback(() => {
    setPlusMenuOpen(false);
    const el = box.current;
    const pos = el?.selectionStart ?? text.length;
    const end = el?.selectionEnd ?? text.length;
    const before = text.slice(0, pos);
    const after = text.slice(end);
    const needsSpace = before.length > 0 && !/\s$/.test(before);
    const inserted = needsSpace ? ' #' : '#';
    const nextText = before + inserted + after;
    const nextCaret = before.length + inserted.length;
    caretTo.current = nextCaret;
    setFocused(true);
    setCaret(nextCaret);
    setDismissedAt(null);
    onChangeText(nextText);
    if (allRecipes.length === 0) {
      void loadRecipes();
    }
    requestAnimationFrame(() => {
      const target = box.current;
      if (target) {
        target.focus();
        target.setSelectionRange(nextCaret, nextCaret);
      }
    });
  }, [text, caretTo, onChangeText, allRecipes.length, loadRecipes]);

  const pickDirectiveEntry = useCallback(
    (entry: DirectiveMenuEntry<SkillItem | EmployeeItem | RecipeItem>) => {
      if (!directive) return;
      const next = text.slice(0, directive.start) + text.slice(caret);
      if (entry.trigger === '/') {
        onAddSkill(entry.raw as SkillItem);
      } else if (entry.trigger === '#') {
        const pickedRecipe = entry.raw as RecipeItem;
        const isEmptyInput =
          next.trim().length === 0 &&
          quotes.length === 0 &&
          skills.length === 0 &&
          employees.length === 0 &&
          recipes.length === 0 &&
          attachCount === 0;
        if (pickedRecipe.has_page && isEmptyInput && onOpenRecipeOverlay) {
          onOpenRecipeOverlay(pickedRecipe);
        } else if (onAddRecipe) {
          onAddRecipe(pickedRecipe);
        } else if (pickedRecipe.has_page && onOpenRecipeOverlay) {
          onOpenRecipeOverlay(pickedRecipe);
        }
      } else if (onAddEmployee) {
        onAddEmployee(entry.raw as EmployeeItem);
      }
      caretTo.current = directive.start;
      setCaret(directive.start);
      onChangeText(next);
    },
    [
      directive,
      text,
      caret,
      quotes.length,
      skills.length,
      employees.length,
      recipes.length,
      attachCount,
      onAddSkill,
      onAddEmployee,
      onAddRecipe,
      onOpenRecipeOverlay,
      onChangeText,
      caretTo,
    ]
  );

  useLayoutEffect(() => {
    const el = box.current;
    if (!el) return;
    el.style.height = 'auto';
    const content = el.scrollHeight;

    if (isCompact && !isComposingRef.current) {
      const shouldCollapse =
        text.length === 0 || (text.trim().length <= 10 && !text.includes('\n'));
      if (!forcedExpanded && !latchedExpanded && !shouldCollapse && content > 32) {
        setLatchedExpanded(true);
        return;
      }
      if (latchedExpanded && shouldCollapse) {
        setLatchedExpanded(false);
        return;
      }
    }

    const effectiveMinLines = isPill ? 1 : isCompact ? Math.max(minLines, 2) : minLines;
    const ceiling = maxLines * LINE_PX;
    el.style.height = `${Math.min(Math.max(content, effectiveMinLines * LINE_PX), ceiling)}px`;
    el.style.overflowY = content > ceiling ? 'auto' : 'hidden';
    if (caretTo.current !== null) {
      const at = caretTo.current;
      caretTo.current = null;
      el.focus();
      el.setSelectionRange(at, at);
      el.scrollTop = el.scrollHeight;
    }
  }, [
    text,
    quotes.length,
    minLines,
    maxLines,
    caretTo,
    isCompact,
    isPill,
    forcedExpanded,
    latchedExpanded,
    imeTick,
  ]);

  const takeFiles = useCallback(
    (files: FileList | File[] | null) => {
      if (!files || files.length === 0) return;
      void onAddFiles(files);
    },
    [onAddFiles]
  );

  const handlePaste = useCallback(
    (e: ClipboardEvent<HTMLTextAreaElement>) => {
      const extracted = extractClipboardFiles(e.clipboardData);
      if (extracted.length > 0) {
        e.preventDefault();
        takeFiles(e.clipboardData?.files?.length ? e.clipboardData.files : extracted);
        return;
      }
      if (!onAddQuote) return;
      const pasted = e.clipboardData?.getData('text/plain') ?? '';
      if (!pasted.includes('"""')) return;
      if (onUpdateQuoteNote) {
        const extracted = extractPairedQuotesFromText(pasted);
        if (!extracted.hasQuotes) return;
        e.preventDefault();
        for (const q of extracted.quotes) {
          onAddQuote(q.text, undefined, {
            ...(q.note ? { note: q.note } : {}),
            ...(q.sourceFile ? { sourceFile: q.sourceFile } : {}),
          });
        }
        const el = box.current;
        const start = el?.selectionStart ?? text.length;
        const end = el?.selectionEnd ?? text.length;
        const inserted = extracted.summary;
        const nextText = text.slice(0, start) + inserted + text.slice(end);
        caretTo.current = start + inserted.length;
        onChangeText(nextText);
        return;
      }
      const parsed = parseTextQuoteBlocks(pasted);
      if (!parsed.hasQuotes) return;
      e.preventDefault();
      for (const q of parsed.quotes) {
        onAddQuote(q.text);
      }
      const el = box.current;
      const start = el?.selectionStart ?? text.length;
      const end = el?.selectionEnd ?? text.length;
      const inserted = parsed.userPrompt;
      const nextText = text.slice(0, start) + inserted + text.slice(end);
      caretTo.current = start + inserted.length;
      onChangeText(nextText);
    },
    [takeFiles, onAddQuote, onUpdateQuoteNote, text, onChangeText, caretTo]
  );

  const handleKeyDown = useCallback(
    (e: KeyboardEvent<HTMLTextAreaElement>) => {
      if (menuOpen && !e.nativeEvent.isComposing) {
        if (e.key === 'Escape') {
          e.preventDefault();
          setDismissedAt(directiveId);
          return;
        }
        if (menuEntries.length) {
          if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
            e.preventDefault();
            const step = e.key === 'ArrowDown' ? 1 : -1;
            setMenuActive((i) => (i + step + menuEntries.length) % menuEntries.length);
            return;
          }
          if ((e.key === 'Enter' && !e.metaKey && !e.ctrlKey && !e.shiftKey) || e.key === 'Tab') {
            e.preventDefault();
            pickDirectiveEntry(menuEntries[Math.min(menuActive, menuEntries.length - 1)]);
            return;
          }
        }
      }
      if (e.key === 'Tab' && e.shiftKey && !e.nativeEvent.isComposing && onUpdateQuoteNote && hasQuotes) {
        const shellEl = box.current?.closest('[data-testid$="-shell"]') ?? box.current?.parentElement;
        const noteInputs = shellEl
          ? Array.from(shellEl.querySelectorAll<HTMLTextAreaElement>('[data-testid="pq-note-input"]'))
          : [];
        if (noteInputs.length > 0) {
          e.preventDefault();
          const lastInput = noteInputs[noteInputs.length - 1];
          lastInput.focus();
          lastInput.setSelectionRange(lastInput.value.length, lastInput.value.length);
          return;
        }
      }
      if (e.key === 'Escape' && onCancel && !e.nativeEvent.isComposing) {
        e.preventDefault();
        onCancel();
        return;
      }
      if (e.key === 'Enter' && (e.metaKey || e.ctrlKey) && !e.nativeEvent.isComposing) {
        e.preventDefault();
        if (canSubmit) void onSubmit();
      }
    },
    [
      canSubmit,
      onSubmit,
      onCancel,
      menuOpen,
      menuEntries,
      menuActive,
      directiveId,
      pickDirectiveEntry,
      onUpdateQuoteNote,
      hasQuotes,
    ]
  );

  const menuOverlay =
    menuOpen && directive ? (
      <DirectiveMenu
        trigger={directive.trigger}
        entries={menuEntries}
        activeIndex={Math.min(menuActive, Math.max(menuEntries.length - 1, 0))}
        placement={menuPlacement}
        titleText={
          directive.trigger === '@'
            ? t('workbench.employees.menuTitle')
            : directive.trigger === '#'
              ? t('workbench.recipes.menuTitle')
              : t('workbench.skills.menuTitle')
        }
        testId={
          directive.trigger === '@'
            ? 'employee-menu'
            : directive.trigger === '#'
              ? 'recipe-menu'
              : 'skill-menu'
        }
        itemTestId={
          directive.trigger === '@'
            ? 'employee-menu-item'
            : directive.trigger === '#'
              ? 'recipe-menu-item'
              : 'skill-menu-item'
        }
        emptyTestId={
          directive.trigger === '@'
            ? 'employee-menu-empty'
            : directive.trigger === '#'
              ? 'recipe-menu-empty'
              : 'skill-menu-empty'
        }
        emptyText={
          directive.trigger === '@'
            ? t('workbench.employees.noMatch')
            : directive.trigger === '#'
              ? t('workbench.recipes.noMatch')
              : t('workbench.skills.noMatch')
        }
        onSelect={pickDirectiveEntry}
        onHover={setMenuActive}
      />
    ) : null;

  const directivesBlock = hasDirectives ? (
    <div
      data-testid={`${idPrefix}-skills`}
      data-has-employees={employees.length > 0 ? 'yes' : 'no'}
      data-has-skills={skills.length > 0 ? 'yes' : 'no'}
      data-has-recipes={recipes.length > 0 ? 'yes' : 'no'}
      className="mb-1.5 flex flex-wrap gap-1.5"
    >
      {employees.map((emp) => (
        <EmployeeQuote
          key={emp.member_post_id}
          id={emp.member_post_id}
          title={emp.title}
          kernel={emp.agent_kernel}
          description={emp.work_scope || emp.description}
          onRemove={onRemoveEmployee ? () => onRemoveEmployee(emp.member_post_id) : undefined}
        />
      ))}
      {skills.map((skill) => (
        <SkillQuote
          key={skill.name}
          name={skill.name}
          description={skill.description}
          onRemove={() => onRemoveSkill(skill.name)}
        />
      ))}
      {recipes.map((rec) => (
        <RecipeQuote
          key={rec.name}
          name={rec.name}
          title={resolveRecipeTitle(rec)}
          hasPage={Boolean(rec.has_page)}
          description={rec.description}
          onRemove={onRemoveRecipe ? () => onRemoveRecipe(rec.name) : undefined}
        />
      ))}
    </div>
  ) : null;

  const quotesBlock = hasQuotes ? (
    <ComposerTextQuotes
      quotes={quotes}
      onRemove={onRemoveQuote}
      onUpdateNote={onUpdateQuoteNote}
      onClearAll={onClearQuotes}
      onSubmit={
        canSubmit
          ? () => {
              void onSubmit();
            }
          : undefined
      }
      onCancel={onCancel}
      onFocusMainInput={() => {
        const el = box.current;
        if (!el) return;
        el.focus();
        el.setSelectionRange(el.value.length, el.value.length);
      }}
      focusQuoteId={focusQuoteId}
      idPrefix={idPrefix}
    />
  ) : null;

  if (isCompact) {
    const compactMinLines = isPill ? 1 : Math.max(minLines, 2);
    const shellRadius = isPill ? 'rounded-[24px]' : 'rounded-[20px]';
    return (
      <div
        data-testid={`${idPrefix}-shell`}
        data-variant={variant}
        data-expanded={isExpanded ? 'yes' : 'no'}
        data-focused={focused && !submitting ? 'yes' : 'no'}
        className={`wb-composer-shell relative transition-[border-radius,border-color,box-shadow] duration-150 ease-out ${shellRadius} ${className}`}
      >
        {topEdgeOverlay}
        {menuOverlay}

        <div
          data-compact={isPill ? 'true' : 'false'}
          className={`wb-pcb-grid relative min-w-0 ${
            isPill ? 'min-h-[46px] rounded-[24px] px-2 py-[6px]' : 'rounded-[20px] px-3 py-2'
          }`}
        >
          <input
            ref={filePicker}
            type="file"
            multiple
            hidden
            data-testid={`${idPrefix}-file`}
            onChange={(e) => {
              takeFiles(e.target.files);
              e.target.value = '';
            }}
          />

          {!isPill && hasTopSlot ? (
            <div className="mb-1.5 min-w-0 [grid-area:top]">
              {headerSlot ? <div className="mb-1.5">{headerSlot}</div> : null}
              {directivesBlock}
              {quotesBlock}
              {bannerSlot}
            </div>
          ) : null}

          <textarea
            key="prompt-textarea"
            ref={box}
            id={textareaId}
            aria-labelledby={ariaLabelledBy}
            data-testid={`${idPrefix}-input`}
            autoFocus={autoFocus}
            value={text}
            onChange={(e) => {
              onChangeText(e.target.value);
              setCaret(e.target.selectionStart ?? e.target.value.length);
            }}
            onSelect={(e) => setCaret(e.currentTarget.selectionStart ?? 0)}
            onCompositionStart={() => {
              isComposingRef.current = true;
            }}
            onCompositionEnd={() => {
              isComposingRef.current = false;
              setImeTick((n) => n + 1);
            }}
            onPaste={handlePaste}
            onKeyDown={handleKeyDown}
            onFocus={() => setFocused(true)}
            onBlur={() => setFocused(false)}
            disabled={disabled}
            rows={compactMinLines}
            placeholder={placeholder}
            className={`w-full min-w-0 resize-none bg-transparent text-[16px] leading-6 text-text-primary outline-none focus-visible:shadow-none placeholder:text-text-muted disabled:cursor-not-allowed [grid-area:input] ${
              isPill ? 'min-h-[24px] py-0' : 'min-h-[48px]'
            }`}
          />

          {!isPill && attachmentSlot ? (
            <div className="mt-1.5 min-w-0 [grid-area:attachments]">{attachmentSlot}</div>
          ) : null}

          <div className={isPill ? 'shrink-0 [grid-area:pick]' : 'mt-1.5 shrink-0 [grid-area:pick]'}>
            {isPill && renderLeftActions ? (
              renderLeftActions
            ) : !isPill && attachButtonLabel ? (
              <button
                type="button"
                data-testid={`${idPrefix}-pick`}
                disabled={disabled || attachCount >= MAX_ATTACHMENTS}
                title={attachButtonLabel}
                aria-label={attachButtonLabel}
                onClick={() => filePicker.current?.click()}
                className={
                  attachIconOnly
                    ? 'inline-flex h-7 w-7 items-center justify-center rounded-[8px] text-text-secondary transition-colors hover:bg-bg-hover hover:text-text-primary disabled:opacity-40'
                    : 'inline-flex h-7 items-center gap-1.5 rounded-[8px] px-2.5 text-[12px] text-text-secondary transition-colors hover:bg-bg-hover hover:text-text-primary disabled:opacity-40'
                }
              >
                <Paperclip size={attachIconOnly ? 14 : 13} strokeWidth={1.6} />
                {attachIconOnly ? null : attachButtonLabel}
              </button>
            ) : supportsRecipes ? (
              <div ref={plusMenuRef} className="relative">
                <button
                  type="button"
                  data-testid={`${idPrefix}-pick`}
                  aria-label={t('workbench.composer.plusMenuAria')}
                  aria-haspopup="menu"
                  aria-expanded={plusMenuOpen}
                  title={t('workbench.composer.plusMenuTitle')}
                  disabled={disabled}
                  onClick={() => setPlusMenuOpen((prev) => !prev)}
                  className="flex h-8 w-8 shrink-0 items-center justify-center rounded-full text-text-secondary transition-colors hover:bg-bg-hover hover:text-text-primary disabled:opacity-40"
                >
                  <Plus size={17} strokeWidth={1.6} />
                </button>
                {plusMenuOpen ? (
                  <div
                    role="menu"
                    data-testid={`${idPrefix}-plus-menu`}
                    className="wb-plus-menu"
                  >
                    <button
                      type="button"
                      role="menuitem"
                      data-testid={`${idPrefix}-plus-open-recipe`}
                      onClick={triggerRecipeDirective}
                      className="wb-plus-menu-item"
                    >
                      <Layers size={14} strokeWidth={1.6} />
                      <span>{t('workbench.recipes.openFromPlus')}</span>
                      <kbd className="wb-plus-menu-kbd">#</kbd>
                    </button>
                    <button
                      type="button"
                      role="menuitem"
                      data-testid={`${idPrefix}-plus-attach`}
                      disabled={attachCount >= MAX_ATTACHMENTS}
                      onClick={() => {
                        setPlusMenuOpen(false);
                        filePicker.current?.click();
                      }}
                      className="wb-plus-menu-item"
                    >
                      <Paperclip size={14} strokeWidth={1.6} />
                      <span>{t('workbench.composer.addAttachment')}</span>
                    </button>
                  </div>
                ) : null}
              </div>
            ) : (
              <button
                type="button"
                data-testid={`${idPrefix}-pick`}
                aria-label={t('workbench.composer.addAttachment')}
                title={t('workbench.composer.addAttachment')}
                disabled={disabled || attachCount >= MAX_ATTACHMENTS}
                onClick={() => filePicker.current?.click()}
                className="flex h-8 w-8 shrink-0 items-center justify-center rounded-full text-text-secondary transition-colors hover:bg-bg-hover hover:text-text-primary disabled:opacity-40"
              >
                <Plus size={17} strokeWidth={1.6} />
              </button>
            )}
          </div>

          {!isPill && kbdHintSlot ? (
            <div className="mt-1.5 min-w-0 px-1.5 [grid-area:spacer]">{kbdHintSlot}</div>
          ) : null}

          <div
            className={
              isPill
                ? 'flex shrink-0 items-center gap-1.5 [grid-area:actions]'
                : 'mt-1.5 flex shrink-0 items-center gap-1.5 justify-self-end [grid-area:actions]'
            }
          >
            {rightActionsSlot}

            {!hideSubmitButton ? (
              <button
                type="button"
                data-testid={submitTestId ?? `${idPrefix}-send`}
                aria-label={submitAriaLabel ?? submitLabel}
                title={submitAriaLabel ?? submitLabel}
                disabled={!canSubmit}
                onClick={() => void onSubmit()}
                className={
                  isPill && !showSubmitTextInPill
                    ? `flex h-8 w-8 shrink-0 items-center justify-center rounded-full transition-colors disabled:cursor-not-allowed ${
                        submitting
                          ? 'bg-bg-active text-text-secondary'
                          : canSubmit
                            ? 'bg-accent-primary text-[var(--text-on-accent)] hover:brightness-105'
                            : 'bg-bg-active text-text-dim'
                      }`
                    : `flex h-8 shrink-0 items-center gap-1.5 rounded-full px-3.5 text-[12.5px] font-medium transition-colors disabled:cursor-not-allowed ${
                        submitting
                          ? 'bg-bg-active text-text-secondary'
                          : canSubmit
                            ? 'bg-accent-primary text-[var(--text-on-accent)] hover:brightness-105'
                            : 'bg-bg-active text-text-dim'
                      }`
                }
              >
                {submitting ? (
                  <Loader2 size={isPill && !showSubmitTextInPill ? 15 : 13} className="animate-spin" />
                ) : isPill && !showSubmitTextInPill ? (
                  <ArrowUp size={16} strokeWidth={2} />
                ) : (
                  <SendHorizontal size={13} />
                )}
                {isPill && !showSubmitTextInPill ? (
                  <span className="sr-only">
                    {submitting ? (submittingLabel ?? submitLabel) : submitLabel}
                  </span>
                ) : (
                  <>
                    <span>{submitting ? (submittingLabel ?? submitLabel) : submitLabel}</span>
                    {!submitting && submitSubLabel ? (
                      <span className="wb-submit-sub btn-sub">{submitSubLabel}</span>
                    ) : null}
                  </>
                )}
              </button>
            ) : null}
          </div>
        </div>
        {statusChipSlot || kbdHintSlot ? (
          <div className="flex items-center justify-between gap-2 px-3 py-1">
            <div className="min-w-0">{statusChipSlot}</div>
            {isPill && kbdHintSlot ? <div className="shrink-0">{kbdHintSlot}</div> : null}
          </div>
        ) : null}
      </div>
    );
  }

  return (
    <div
      className={`relative rounded-[12px] border transition-[border-color,box-shadow] ${
        submitting
          ? 'border-border-strong'
          : focused
            ? 'border-[var(--border-accent)] [box-shadow:var(--focus-ring)]'
            : 'border-border-strong'
      } ${className}`}
    >
      {topEdgeOverlay}
      {menuOverlay}

      {/* 内描边与决策卡同一套：浅色下把白底卡片从白底页面上勾出来，box-shadow 不参与布局。 */}
      <div className="relative min-w-0 rounded-[12px] bg-bg-card px-3 py-2.5 [box-shadow:inset_0_0_0_1px_var(--border-card)]">
        <input
          ref={filePicker}
          type="file"
          multiple
          hidden
          data-testid={`${idPrefix}-file`}
          onChange={(e) => {
            takeFiles(e.target.files);
            e.target.value = '';
          }}
        />

        {headerSlot ? <div className="mb-1.5">{headerSlot}</div> : null}

        {directivesBlock}

        {quotesBlock}

        {bannerSlot}

        <textarea
          ref={box}
          id={textareaId}
          aria-labelledby={ariaLabelledBy}
          data-testid={`${idPrefix}-input`}
          autoFocus={autoFocus}
          value={text}
          onChange={(e) => {
            onChangeText(e.target.value);
            setCaret(e.target.selectionStart ?? e.target.value.length);
          }}
          onSelect={(e) => setCaret(e.currentTarget.selectionStart ?? 0)}
          onPaste={handlePaste}
          onKeyDown={handleKeyDown}
          onFocus={() => setFocused(true)}
          onBlur={() => setFocused(false)}
          disabled={disabled}
          rows={minLines}
          placeholder={placeholder}
          className="min-h-[48px] w-full resize-none bg-transparent text-[16px] leading-6 text-text-primary outline-none focus-visible:shadow-none placeholder:text-text-muted disabled:cursor-not-allowed"
        />

        {attachmentSlot ? <div className="mt-1.5">{attachmentSlot}</div> : null}

        <div className="mt-1 flex items-center gap-2">
          {attachButtonLabel ? (
            <button
              type="button"
              data-testid={`${idPrefix}-pick`}
              disabled={disabled || attachCount >= MAX_ATTACHMENTS}
              onClick={() => filePicker.current?.click()}
              className="inline-flex h-7 items-center gap-1.5 rounded-[8px] px-2.5 text-[12px] text-text-secondary transition-colors hover:bg-bg-hover hover:text-text-primary disabled:opacity-40"
            >
              <Paperclip size={13} strokeWidth={1.5} />
              {attachButtonLabel}
            </button>
          ) : (
            <button
              type="button"
              data-testid={`${idPrefix}-pick`}
              aria-label={t('workbench.composer.addAttachment')}
              title={t('workbench.composer.addAttachment')}
              disabled={disabled || attachCount >= MAX_ATTACHMENTS}
              onClick={() => filePicker.current?.click()}
              className="flex h-7 w-7 shrink-0 items-center justify-center rounded-[8px] text-text-muted transition-colors hover:bg-bg-hover hover:text-text-primary disabled:opacity-40"
            >
              <Plus size={16} strokeWidth={1.5} />
            </button>
          )}

          <span className="flex-1" />

          {rightActionsSlot}

          <button
            type="button"
            data-testid={submitTestId ?? `${idPrefix}-send`}
            aria-label={submitAriaLabel ?? submitLabel}
            disabled={!canSubmit}
            onClick={() => void onSubmit()}
            className={`flex h-7 shrink-0 items-center gap-1.5 rounded-[8px] px-3 text-[12px] font-medium disabled:cursor-not-allowed disabled:opacity-40 ${
              submitting
                ? 'bg-bg-active text-text-secondary'
                : 'bg-accent-primary text-[var(--text-on-accent)]'
            }`}
          >
            {submitting ? (
              <Loader2 size={13} className="animate-spin" />
            ) : (
              <SendHorizontal size={13} />
            )}
            {submitting ? (submittingLabel ?? submitLabel) : submitLabel}
          </button>
        </div>
      </div>
    </div>
  );
}
