/**
 * SessionRecipeOverlay — 会话内留背影保活配方模态浮层（PM-RELEASE-20261217-SESSION-RECIPE-OVERLAY-1）。
 *
 * 严格遵循双层同构本体与 06b 返修铁律：
 * - 全部显隐、选区快照、截图内存附件与瞬时输入框状态均归 L1 会话作用域瞬态，不膨胀前端本体；
 * - 尺寸约 90vw × 88vh，复用全站 `.ui-modal-backdrop` 与 `.ui-modal-frame` 双层微边令牌；
 * - 常态 100% 纯净、零固定输入框；按需浮出 100% 真复用的 `PromptComposerBox` 两头圆胶囊输入盒
 *   + 正上方独立托盘（对称 1px 细边框、无左侧粗竖线、无独立标题顶栏与底栏杂项）；
 * - 发问一律经 L2 `sendSessionMessage(source: 'recipe_overlay')` 归属锁死的 `boundSessionId`，
 *   失败时内存无损回弹草稿与截图，截图 dataUrl 绝不落入 IndexedDB；
 * - 监听 L2 `RECIPE_STATE_CHANGED` 执行脏态探测：只读态保滚动原地安全刷新，编辑脏态非阻塞提示不丢字。
 */

import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import {
  Check,
  Layers,
  MessageSquarePlus,
  Mic,
  Minimize2,
  Monitor,
  RotateCw,
  Square,
  X,
} from 'lucide-react';
import { recipeAppUrl } from '@/api/client';
import { sendSessionMessage } from '@/commands/sessionCommands';
import { useAttachments, type AttachedDoc, type AttachedImage } from '@/hooks/useAttachments';
import { useVoiceCommandController } from '@/hooks/useVoiceCommandController';
import { selectSessionSending } from '@/selectors/sessionWorkbenchSelectors';
import { getSessionSyncEngine } from '@/services/sessionSyncEngine';
import { useSessionLedgerStore } from '@/stores/sessionLedgerStore';
import VirtualPointerOverlay, {
  type SpotlightRectState,
  type VirtualCursorState,
} from '@/components/shared/VirtualPointerOverlay';
import { executeRecipeDomActionBatch } from '@/utils/recipeDomActionBridge';
import {
  buildRecipeOverlayPrompt,
  isEditableElement,
  isIframeDirty,
  isRecipeBridgeMessage,
  RECIPE_BRIDGE_PROTOCOL,
  RECIPE_BRIDGE_VERSION,
  RECIPE_OVERLAY_FIRST_TIP_KEY,
  type HostStateChangedBridgeMessage,
  type RecipeBridgeCapabilities,
  type RecipeBridgeContext,
} from '@/utils/recipeOverlayBridge';
import PromptComposerBox, { extractClipboardFiles } from './PromptComposerBox';

export interface SessionRecipeOverlayRecord {
  sessionId: string;
  recipeName: string;
  recipeTitle?: string | null;
  slot: string;
  resourceId?: string;
  minimized: boolean;
  openedAt: number;
}

export interface SessionRecipeOverlayProps {
  /** 不可变绑定归属会话 ID（所有发送与交互死锁在该会话，绝不跨会话串台）。 */
  boundSessionId: string;
  record: SessionRecipeOverlayRecord;
  /** 仅当所在会话是当前激活会话且未保活收起时可见与响应快捷键。 */
  visible: boolean;
  sessionRunning: boolean;
  onMinimize: (sessionId: string) => void;
  onClose: (sessionId: string) => void;
  onUpgradeToDesktop?: (recipeName: string, slot: string) => void;
  onSent?: () => void | Promise<void>;
}

interface OverlayQuoteItem {
  id: string;
  text: string;
}

export default function SessionRecipeOverlay({
  boundSessionId,
  record,
  visible,
  sessionRunning,
  onMinimize,
  onClose,
  onUpgradeToDesktop,
  onSent,
}: SessionRecipeOverlayProps) {
  const { t } = useTranslation();
  const [reloadKey, setReloadKey] = useState(0);
  const iframeRef = useRef<HTMLIFrameElement>(null);

  // ── L1 纯瞬态：瞬时输入盒、草稿、选区快照、内存图片附件（绝不写 IndexedDB） ──
  const [askOpen, setAskOpen] = useState(false);
  const [askText, setAskText] = useState('');
  const [askQuotes, setAskQuotes] = useState<OverlayQuoteItem[]>([]);
  const [submitting, setSubmitting] = useState(false);
  const {
    images,
    documents,
    addFiles,
    removeImage,
    removeDocument,
    clear: clearAttachments,
    restore: restoreAttachments,
  } = useAttachments();

  const quoteSeqRef = useRef(0);
  const frozenSelectionRef = useRef<string>('');
  const lastEditAtRef = useRef<number>(0);
  const pendingScrollRestoreRef = useRef<{ x: number; y: number } | null>(null);
  const iframeCleanupRef = useRef<(() => void) | null>(null);
  // 阶段 5：frago-recipe-bridge v1 握手能力与对象/段落上下文锚点（纯 L1 瞬态）
  const bridgeCapsRef = useRef<RecipeBridgeCapabilities>({});
  const bridgeContextRef = useRef<RecipeBridgeContext>({});

  // ── 脏态保护刷新与温和同步反馈 ──
  const [dirtyRefreshPending, setDirtyRefreshPending] = useState(false);
  const [justSynced, setJustSynced] = useState(false);
  const syncedTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  // ── 首次打开 4 秒自动淡出一次性轻提示（仅 localStorage 记已读，严禁进 L3 账本） ──
  const [showFirstTip, setShowFirstTip] = useState(false);

  // ── 阶段 4：共享虚拟光标、聚光灯标注与同源动作批取消令牌 ──
  const [virtualCursor, setVirtualCursor] = useState<VirtualCursorState>({
    visible: false,
    x: 0,
    y: 0,
  });
  const [spotlight, setSpotlight] = useState<SpotlightRectState | null>(null);
  const [actionBatchRunning, setActionBatchRunning] = useState(false);
  const actionAbortRef = useRef<AbortController | null>(null);

  const abortActiveDomActions = useCallback(() => {
    if (actionAbortRef.current) {
      actionAbortRef.current.abort();
      actionAbortRef.current = null;
    }
    setActionBatchRunning(false);
    setVirtualCursor({ visible: false, x: 0, y: 0 });
    setSpotlight(null);
  }, []);

  // ── 阶段 4：会话解耦实时语音指挥（复用三档零密钥前厅 auto_send=false，走 L2 统一发送，零 desktop-operator 污染） ──
  const handleVoiceTranscript = useCallback(
    async (spokenText: string) => {
      if (boundSessionId !== record.sessionId) return;
      const prompt = buildRecipeOverlayPrompt({
        recipeName: record.recipeName,
        slot: record.slot,
        resourceId: record.resourceId,
        userText: spokenText,
      });
      await sendSessionMessage({
        sessionId: boundSessionId,
        text: prompt,
        source: 'recipe_overlay',
        wait: false,
      });
      await onSent?.();
    },
    [boundSessionId, record.sessionId, record.recipeName, record.slot, record.resourceId, onSent]
  );

  const voice = useVoiceCommandController({
    active: visible,
    sessionId: boundSessionId,
    onTranscript: handleVoiceTranscript,
    hasRunningWork: actionBatchRunning,
    onEmergencyAbort: abortActiveDomActions,
  });

  // ── 订阅 L2 全局唯一同步引擎的 RECIPE_UI_ACTION 动作批次 ──
  useEffect(() => {
    const engine = getSessionSyncEngine();
    return engine.onRecipeUiAction((ev) => {
      if (ev.recipe !== record.recipeName) return;
      if ((ev.slot || 'default') !== (record.slot || 'default')) return;
      if (ev.sessionId && ev.sessionId !== boundSessionId) return;

      if (ev.actions.some((a) => a.op === 'abort')) {
        abortActiveDomActions();
        return;
      }

      if (actionAbortRef.current) {
        actionAbortRef.current.abort();
      }
      const controller = new AbortController();
      actionAbortRef.current = controller;
      void executeRecipeDomActionBatch(iframeRef.current, ev.actions, controller.signal, {
        setCursor: setVirtualCursor,
        setSpotlight,
        onRunningChange: setActionBatchRunning,
      });
    });
  }, [record.recipeName, record.slot, boundSessionId, abortActiveDomActions]);

  useEffect(() => {
    if (!visible) {
      abortActiveDomActions();
    }
  }, [visible, abortActiveDomActions]);

  useEffect(() => {
    return () => {
      abortActiveDomActions();
    };
  }, [abortActiveDomActions]);

  const ledgerEntry = useSessionLedgerStore((state) => state.sessionsById[boundSessionId]);
  const ledgerSending = useMemo(() => selectSessionSending(ledgerEntry), [ledgerEntry]);
  const isBusy = sessionRunning || ledgerSending || submitting || actionBatchRunning;

  const src = recipeAppUrl(record.recipeName, record.slot === 'default' ? null : record.slot);
  const displayName =
    record.recipeTitle && record.recipeTitle !== record.recipeName
      ? record.recipeTitle
      : record.recipeName.replace(/_/g, ' ');

  useEffect(() => {
    if (!visible) return;
    let alreadySeen = false;
    try {
      alreadySeen = window.localStorage.getItem(RECIPE_OVERLAY_FIRST_TIP_KEY) === '1';
    } catch {
      alreadySeen = true;
    }
    if (alreadySeen) return;
    setShowFirstTip(true);
    try {
      window.localStorage.setItem(RECIPE_OVERLAY_FIRST_TIP_KEY, '1');
    } catch {
      /* ignore storage errors */
    }
    const timer = setTimeout(() => {
      setShowFirstTip(false);
    }, 4000);
    return () => clearTimeout(timer);
  }, [visible]);

  useEffect(() => {
    return () => {
      if (syncedTimerRef.current) clearTimeout(syncedTimerRef.current);
      iframeCleanupRef.current?.();
    };
  }, []);

  const flashSyncedBadge = useCallback(() => {
    setJustSynced(true);
    if (syncedTimerRef.current) clearTimeout(syncedTimerRef.current);
    syncedTimerRef.current = setTimeout(() => {
      setJustSynced(false);
    }, 2000);
  }, []);

  const appendFrozenSelectionIfAny = useCallback(() => {
    const sel = frozenSelectionRef.current.trim();
    if (sel.length < 2) return;
    setAskQuotes((prev) => {
      if (prev.some((q) => q.text === sel)) return prev;
      return [...prev, { id: `rq_${(quoteSeqRef.current += 1)}`, text: sel }];
    });
  }, []);

  const openAskComposer = useCallback(
    (options?: { withFrozenSelection?: boolean }) => {
      if (options?.withFrozenSelection !== false) {
        appendFrozenSelectionIfAny();
      }
      setShowFirstTip(false);
      setAskOpen(true);
    },
    [appendFrozenSelectionIfAny]
  );

  const handleSafeReload = useCallback(() => {
    setDirtyRefreshPending(false);
    try {
      const win = iframeRef.current?.contentWindow;
      if (win) {
        pendingScrollRestoreRef.current = { x: win.scrollX || 0, y: win.scrollY || 0 };
      }
    } catch {
      pendingScrollRestoreRef.current = null;
    }
    setReloadKey((k) => k + 1);
  }, []);

  // ── 阶段 5：监听同源配方 iframe 通过 frago-recipe-bridge v1 上报的 ready 与 context ──
  useEffect(() => {
    const onMessage = (e: MessageEvent) => {
      if (e.origin && typeof window !== 'undefined' && window.location?.origin && e.origin !== window.location.origin) {
        return;
      }
      const win = iframeRef.current?.contentWindow;
      if (win && e.source && e.source !== win) return;
      if (!isRecipeBridgeMessage(e.data)) return;

      if (e.data.type === 'frago:recipe:ready') {
        bridgeCapsRef.current = { ...(e.data.capabilities ?? {}) };
      } else if (e.data.type === 'frago:recipe:context') {
        bridgeContextRef.current = {
          resourceId: e.data.resourceId ?? bridgeContextRef.current.resourceId,
          anchorText: e.data.anchorText ?? bridgeContextRef.current.anchorText,
          rev: typeof e.data.rev === 'number' ? e.data.rev : bridgeContextRef.current.rev,
          dirty: typeof e.data.dirty === 'boolean' ? e.data.dirty : bridgeContextRef.current.dirty,
        };
      }
    };
    window.addEventListener('message', onMessage);
    return () => window.removeEventListener('message', onMessage);
  }, []);

  // ── 监听 L2 全局唯一同步引擎的 RECIPE_STATE_CHANGED：优先走协议级无闪烁热更新，存量配方回退脏态保护刷新 ──
  useEffect(() => {
    const engine = getSessionSyncEngine();
    return engine.onRecipeStateChanged((ev) => {
      if (ev.recipe !== record.recipeName) return;
      if ((ev.slot || 'default') !== (record.slot || 'default')) return;

      // 阶段 5：已握手声明 hotReload 的标杆配方走 postMessage 原地增量热更（零整页重载、零闪烁）
      if (bridgeCapsRef.current.hotReload && iframeRef.current?.contentWindow) {
        const bridgeMsg: HostStateChangedBridgeMessage = {
          protocol: RECIPE_BRIDGE_PROTOCOL,
          version: RECIPE_BRIDGE_VERSION,
          type: 'frago:host:state-changed',
          recipe: ev.recipe,
          slot: ev.slot,
          recipeRev: ev.recipeRev,
          mode: ev.mode,
          resourceId: ev.resourceId,
          sourceSessionId: ev.sourceSessionId,
        };
        try {
          iframeRef.current.contentWindow.postMessage(bridgeMsg, window.location.origin || '*');
          setDirtyRefreshPending(false);
          flashSyncedBadge();
          return;
        } catch {
          // postMessage 异常时平滑降级到阶段 3 脏态保护刷新
        }
      }

      let doc: Document | null = null;
      try {
        doc = iframeRef.current?.contentDocument ?? null;
      } catch {
        doc = null;
      }

      if (isIframeDirty(doc, lastEditAtRef.current) || bridgeContextRef.current.dirty === true) {
        // 严禁强刷抹平用户正在进行的直接编辑
        setDirtyRefreshPending(true);
        return;
      }

      handleSafeReload();
      flashSyncedBadge();
    });
  }, [record.recipeName, record.slot, handleSafeReload, flashSyncedBadge]);

  // ── 同源 iframe 捕获阶段事件绑定：选区冻结、非编辑态 ⌘V 贴图、⌘J 唤起、脏态跟踪、四层 Esc ──
  const bindSameOriginIframeListeners = useCallback(() => {
    iframeCleanupRef.current?.();
    iframeCleanupRef.current = null;

    const iframe = iframeRef.current;
    if (!iframe) return;
    let doc: Document | null = null;
    let win: Window | null = null;
    try {
      win = iframe.contentWindow;
      doc = iframe.contentDocument;
    } catch {
      return;
    }
    if (!doc || !win) return;

    // 原地安全刷新后恢复先前滚动位置
    if (pendingScrollRestoreRef.current) {
      const { x, y } = pendingScrollRestoreRef.current;
      pendingScrollRestoreRef.current = null;
      try {
        win.scrollTo(x, y);
      } catch {
        /* ignore scroll restore errors */
      }
    }

    const captureSelection = () => {
      if (!visible) return;
      try {
        const raw = win?.getSelection?.()?.toString()?.trim() ?? '';
        if (raw.length >= 2) {
          frozenSelectionRef.current = raw;
        }
      } catch {
        /* ignore selection errors */
      }
    };

    const onIframeEdit = () => {
      lastEditAtRef.current = Date.now();
    };

    const onIframePaste = (e: ClipboardEvent) => {
      if (!visible) return;
      const activeEl = doc?.activeElement ?? null;
      // 焦点在配方自身可编辑元素内时，100% 放行给配方自己插图/粘字
      if (isEditableElement(e.target) || isEditableElement(activeEl)) {
        lastEditAtRef.current = Date.now();
        return;
      }
      const files = extractClipboardFiles(e.clipboardData);
      const imageFiles = files.filter((f) => f.type.startsWith('image/'));
      if (imageFiles.length === 0) return;
      e.preventDefault();
      void addFiles(imageFiles);
      openAskComposer({ withFrozenSelection: false });
    };

    const onIframeKeyDown = (e: KeyboardEvent) => {
      if (!visible) return;
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'j' && !e.shiftKey && !e.altKey) {
        e.preventDefault();
        openAskComposer({ withFrozenSelection: true });
        return;
      }
      if (e.key === 'Escape' && !e.defaultPrevented) {
        // 第 2 层：瞬时输入框开着时优先仅关输入框
        if (askOpen) {
          e.preventDefault();
          setAskOpen(false);
          return;
        }
        // 第 3 层：若配方内部有可编辑焦点，交由配方处理
        if (isEditableElement(doc?.activeElement ?? null)) {
          return;
        }
        e.preventDefault();
        onMinimize(boundSessionId);
      }
    };

    doc.addEventListener('selectionchange', captureSelection);
    doc.addEventListener('mouseup', captureSelection);
    doc.addEventListener('keyup', captureSelection);
    doc.addEventListener('input', onIframeEdit, true);
    doc.addEventListener('compositionstart', onIframeEdit, true);
    doc.addEventListener('paste', onIframePaste, true);
    doc.addEventListener('keydown', onIframeKeyDown, true);

    iframeCleanupRef.current = () => {
      try {
        doc?.removeEventListener('selectionchange', captureSelection);
        doc?.removeEventListener('mouseup', captureSelection);
        doc?.removeEventListener('keyup', captureSelection);
        doc?.removeEventListener('input', onIframeEdit, true);
        doc?.removeEventListener('compositionstart', onIframeEdit, true);
        doc?.removeEventListener('paste', onIframePaste, true);
        doc?.removeEventListener('keydown', onIframeKeyDown, true);
      } catch {
        /* ignore detached iframe cleanup */
      }
    };
  }, [visible, askOpen, addFiles, openAskComposer, onMinimize, boundSessionId]);

  // 当可见态或 askOpen 变化时重新同步绑定闭包引用
  useEffect(() => {
    bindSameOriginIframeListeners();
  }, [bindSameOriginIframeListeners]);

  // ── 宿主窗口快捷键与非编辑态 ⌘V 贴图监听（仅在前台可见时激活） ──
  useEffect(() => {
    if (!visible) return;

    const onHostKeyDown = (e: KeyboardEvent) => {
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'j' && !e.shiftKey && !e.altKey) {
        e.preventDefault();
        openAskComposer({ withFrozenSelection: true });
        return;
      }
      if (e.key === 'Escape' && !e.defaultPrevented) {
        if (askOpen) {
          e.preventDefault();
          setAskOpen(false);
          return;
        }
        e.preventDefault();
        onMinimize(boundSessionId);
      }
    };

    const onHostPaste = (e: ClipboardEvent) => {
      if (askOpen) return;
      if (isEditableElement(e.target) || isEditableElement(document.activeElement)) return;
      const files = extractClipboardFiles(e.clipboardData);
      const imageFiles = files.filter((f) => f.type.startsWith('image/'));
      if (imageFiles.length === 0) return;
      e.preventDefault();
      void addFiles(imageFiles);
      openAskComposer({ withFrozenSelection: false });
    };

    window.addEventListener('keydown', onHostKeyDown);
    window.addEventListener('paste', onHostPaste);
    return () => {
      window.removeEventListener('keydown', onHostKeyDown);
      window.removeEventListener('paste', onHostPaste);
    };
  }, [visible, askOpen, boundSessionId, onMinimize, addFiles, openAskComposer]);

  const handleBackdropClick = useCallback(
    (e: React.MouseEvent<HTMLDivElement>) => {
      if (e.target === e.currentTarget) {
        onMinimize(boundSessionId);
      }
    },
    [boundSessionId, onMinimize]
  );

  // ── L2 统一发送（严禁平行发送通道；发完即隐输入盒；失败内存无损回弹） ──
  const canAskSubmit =
    !submitting &&
    (askText.trim().length > 0 ||
      askQuotes.length > 0 ||
      images.length > 0 ||
      documents.length > 0);

  const handleSubmitAsk = useCallback(async () => {
    if (!canAskSubmit) return;
    // 发送前硬断言归属锁死当前会话，杜绝跨会话串台
    if (boundSessionId !== record.sessionId) return;

    const draftText = askText;
    const draftQuotes = [...askQuotes];
    const draftImages: AttachedImage[] = [...images];
    const draftDocs: AttachedDoc[] = [...documents];

    let pagePath: string | undefined;
    try {
      const loc = iframeRef.current?.contentWindow?.location;
      if (loc) pagePath = `${loc.pathname}${loc.search}${loc.hash}`;
    } catch {
      pagePath = undefined;
    }

    const prompt = buildRecipeOverlayPrompt({
      recipeName: record.recipeName,
      slot: record.slot,
      pagePath,
      resourceId: bridgeContextRef.current.resourceId ?? record.resourceId,
      anchorText: bridgeContextRef.current.anchorText,
      quotes: draftQuotes.map((q) => q.text),
      imageCount: draftImages.length,
      userText: draftText,
    });

    // 发完立刻隐去输入盒、清空当前草稿并保留浮层纯净态
    setSubmitting(true);
    setAskOpen(false);
    setAskText('');
    setAskQuotes([]);
    frozenSelectionRef.current = '';
    clearAttachments();

    try {
      const result = await sendSessionMessage({
        sessionId: boundSessionId,
        text: prompt,
        images: draftImages.map((im) => im.dataUrl),
        documents: draftDocs.map((d) => ({ name: d.name, data: d.dataUrl })),
        source: 'recipe_overlay',
        wait: false,
      });

      if (result.outcome === 'failed') {
        // 发送失败内存无损回弹草稿、截图与原文引用并重现圆胶囊输入框
        setAskText(draftText);
        setAskQuotes(draftQuotes);
        restoreAttachments(draftImages, draftDocs);
        setAskOpen(true);
        return;
      }

      await onSent?.();
    } catch {
      setAskText(draftText);
      setAskQuotes(draftQuotes);
      restoreAttachments(draftImages, draftDocs);
      setAskOpen(true);
    } finally {
      setSubmitting(false);
    }
  }, [
    canAskSubmit,
    boundSessionId,
    record.sessionId,
    record.recipeName,
    record.slot,
    record.resourceId,
    askText,
    askQuotes,
    images,
    documents,
    clearAttachments,
    restoreAttachments,
    onSent,
  ]);

  const hasTrayItems = askQuotes.length > 0 || images.length > 0 || documents.length > 0;

  return (
    <div
      data-testid={`session-recipe-overlay-${boundSessionId}`}
      data-session-id={boundSessionId}
      data-recipe={record.recipeName}
      data-visible={visible ? 'true' : 'false'}
      hidden={!visible}
      role="dialog"
      aria-modal="true"
      aria-label={displayName}
      onClick={handleBackdropClick}
      className="ui-modal-backdrop ro-backdrop"
    >
      <div
        className="ui-modal-frame ro-frame"
        data-testid="session-recipe-overlay-frame"
        onClick={(e) => e.stopPropagation()}
      >
        <div className="ro-topbar" data-testid="session-recipe-overlay-topbar">
          <div className="ro-topbar-left">
            <Layers size={14} strokeWidth={1.7} className="ro-topbar-icon" aria-hidden="true" />
            <span className="ro-topbar-name" title={record.recipeName}>
              {displayName}
            </span>
            {record.slot && record.slot !== 'default' ? (
              <span className="ro-topbar-slot">{record.slot}</span>
            ) : null}
            <span
              className={`ro-status-chip ${isBusy ? 'is-busy' : 'is-bound'}`}
              data-testid="session-recipe-overlay-status"
            >
              <span className="ro-status-dot" aria-hidden="true" />
              <span>
                {isBusy
                  ? t('workbench.recipeOverlay.statusBusy')
                  : justSynced
                    ? t('workbench.recipeOverlay.statusUpdated')
                    : t('workbench.recipeOverlay.statusBound')}
              </span>
              {justSynced && !isBusy ? <Check size={11} strokeWidth={2.2} aria-hidden="true" /> : null}
            </span>

            {dirtyRefreshPending ? (
              <div
                className="ro-dirty-banner"
                data-testid="session-recipe-overlay-dirty-banner"
                role="status"
              >
                <span>{t('workbench.recipeOverlay.dirtyRefreshHint')}</span>
                <button
                  type="button"
                  className="ro-dirty-refresh-btn"
                  data-testid="session-recipe-overlay-dirty-refresh-btn"
                  onClick={handleSafeReload}
                >
                  {t('workbench.recipeOverlay.dirtyRefreshBtn')}
                </button>
              </div>
            ) : null}
          </div>

          <div className="ro-topbar-right">
            <span className="ro-kbd-hint" data-testid="session-recipe-overlay-kbd">
              {t('workbench.recipeOverlay.kbdHint')}
            </span>

            <button
              type="button"
              className={`ro-icon-btn ${askOpen ? 'is-active' : ''}`}
              data-testid="session-recipe-overlay-ask-btn"
              title={t('workbench.recipeOverlay.askTitle')}
              aria-label={t('workbench.recipeOverlay.askTitle')}
              aria-pressed={askOpen}
              onClick={() => {
                if (askOpen) {
                  setAskOpen(false);
                } else {
                  openAskComposer({ withFrozenSelection: true });
                }
              }}
            >
              <MessageSquarePlus size={14} strokeWidth={1.7} />
            </button>

            <button
              type="button"
              className={`ro-icon-btn ${voice.listening ? 'is-active' : ''}`}
              data-testid="session-recipe-overlay-mic-btn"
              title={t('workbench.recipeOverlay.micTitle')}
              aria-label={t('workbench.recipeOverlay.micTitle')}
              aria-pressed={voice.listening}
              onClick={voice.toggleListening}
            >
              <Mic size={14} strokeWidth={1.7} />
            </button>

            {onUpgradeToDesktop ? (
              <button
                type="button"
                className="ro-text-btn"
                data-testid="session-recipe-overlay-desktop-btn"
                title={t('workbench.recipeOverlay.upgradeDesktopTitle')}
                onClick={() => onUpgradeToDesktop(record.recipeName, record.slot)}
              >
                <Monitor size={13} strokeWidth={1.7} />
                <span>{t('workbench.recipeOverlay.upgradeDesktop')}</span>
              </button>
            ) : null}

            <button
              type="button"
              className="ro-icon-btn"
              data-testid="session-recipe-overlay-reload-btn"
              title={t('recipes.app.reload')}
              aria-label={t('recipes.app.reload')}
              onClick={handleSafeReload}
            >
              <RotateCw size={14} strokeWidth={1.6} />
            </button>

            <button
              type="button"
              className="ro-icon-btn"
              data-testid="session-recipe-overlay-minimize-btn"
              title={t('workbench.recipeOverlay.minimizeTitle')}
              aria-label={t('workbench.recipeOverlay.minimizeTitle')}
              onClick={() => onMinimize(boundSessionId)}
            >
              <Minimize2 size={14} strokeWidth={1.6} />
            </button>

            <button
              type="button"
              className="ro-icon-btn is-close"
              data-testid="session-recipe-overlay-close-btn"
              title={t('workbench.recipeOverlay.closeTitle')}
              aria-label={t('workbench.recipeOverlay.closeTitle')}
              onClick={() => onClose(boundSessionId)}
            >
              <X size={14} strokeWidth={1.7} />
            </button>
          </div>
        </div>

        <div className="ro-stage" data-testid="session-recipe-overlay-stage">
          <iframe
            ref={iframeRef}
            key={reloadKey}
            src={src}
            title={displayName}
            className="ro-iframe"
            data-testid="session-recipe-overlay-iframe"
            onLoad={bindSameOriginIframeListeners}
          />

          {/* 阶段 4：与虚拟桌面共享同一套虚拟光标、点击涟漪与聚光灯标注层 */}
          <VirtualPointerOverlay
            cursor={virtualCursor}
            spotlight={spotlight}
            testIdPrefix="ro-vp"
          />

          {/* 阶段 4：Rev 2 极简语音字幕与亚秒急停条（常态隐形，仅聆听/转写/执行/急停反馈时浮出） */}
          {(voice.listening || voice.transcribing || voice.transcript || actionBatchRunning || voice.abortedFlash) && !askOpen ? (
            <div
              className="ro-voice-bar"
              data-testid="session-recipe-overlay-voice-bar"
              role="status"
            >
              <span className={`ro-voice-dot ${voice.listening ? 'is-live' : ''}`} aria-hidden="true" />
              <span className="ro-voice-text" data-testid="session-recipe-overlay-voice-text">
                {voice.abortedFlash
                  ? t('workbench.recipeOverlay.voiceStopped')
                  : voice.transcript
                    ? voice.transcript
                    : voice.transcribing
                      ? t('workbench.recipeOverlay.voiceTranscribing')
                      : t('workbench.recipeOverlay.voiceListening')}
              </span>
              {(voice.listening || voice.transcribing || actionBatchRunning) ? (
                <button
                  type="button"
                  className="ro-voice-stop-btn"
                  data-testid="session-recipe-overlay-voice-stop-btn"
                  onClick={voice.emergencyAbort}
                >
                  <Square size={10} fill="currentColor" strokeWidth={0} aria-hidden="true" />
                  <span>{t('workbench.recipeOverlay.stopAction')}</span>
                </button>
              ) : null}
            </div>
          ) : null}

          {/* 首次打开 4 秒自动淡出一次性轻提示（常态零教学大横幅） */}
          {showFirstTip && !askOpen ? (
            <div
              className="ro-first-tip"
              data-testid="session-recipe-overlay-first-tip"
              role="status"
            >
              {t('workbench.recipeOverlay.firstTip')}
            </div>
          ) : null}

          {/* 06b 返修铁律：常态零固定输入框；按需浮出正上方独立托盘 + 100% 真复用 PromptComposerBox 两头圆胶囊 */}
          {askOpen ? (
            <div
              className="ro-float-composer-wrap"
              data-testid="ro-float-composer-wrap"
            >
              {hasTrayItems ? (
                <div className="ro-float-tray" data-testid="ro-float-tray">
                  {askQuotes.map((q) => (
                    <div
                      key={q.id}
                      className="ro-float-card"
                      data-testid="ro-float-quote-card"
                    >
                      <div className="min-w-0 flex-1">
                        <div className="ro-float-quote-text">{q.text}</div>
                        <span className="ro-float-src-tag" data-testid="ro-float-src-tag">
                          {t('workbench.recipeOverlay.askFrom', { name: record.recipeName })}
                        </span>
                      </div>
                      <button
                        type="button"
                        className="ro-icon-btn"
                        aria-label={t('common.remove', 'Remove')}
                        onClick={() =>
                          setAskQuotes((prev) => prev.filter((item) => item.id !== q.id))
                        }
                      >
                        <X size={12} />
                      </button>
                    </div>
                  ))}
                  {images.map((im) => (
                    <div
                      key={im.id}
                      className="ro-float-card"
                      data-testid="ro-float-image-card"
                    >
                      <img src={im.dataUrl} alt={im.name} className="ro-float-thumb" />
                      <div className="min-w-0 flex-1">
                        <div className="truncate text-[12px] text-text-primary">{im.name}</div>
                        <span className="ro-float-src-tag" data-testid="ro-float-src-tag">
                          {t('workbench.recipeOverlay.askFrom', { name: record.recipeName })}
                        </span>
                      </div>
                      <button
                        type="button"
                        className="ro-icon-btn"
                        aria-label={t('common.remove', 'Remove')}
                        onClick={() => removeImage(im.id)}
                      >
                        <X size={12} />
                      </button>
                    </div>
                  ))}
                  {documents.map((doc) => (
                    <div
                      key={doc.id}
                      className="ro-float-card"
                      data-testid="ro-float-doc-card"
                    >
                      <div className="min-w-0 flex-1">
                        <div className="truncate text-[12px] text-text-primary">{doc.name}</div>
                        <span className="ro-float-src-tag">
                          {t('workbench.recipeOverlay.askFrom', { name: record.recipeName })}
                        </span>
                      </div>
                      <button
                        type="button"
                        className="ro-icon-btn"
                        aria-label={t('common.remove', 'Remove')}
                        onClick={() => removeDocument(doc.id)}
                      >
                        <X size={12} />
                      </button>
                    </div>
                  ))}
                </div>
              ) : null}

              <PromptComposerBox
                variant="compact"
                minLines={1}
                maxLines={6}
                hasExtraContent={false}
                showSubmitTextInPill
                autoFocus
                className="ro-float-pill-shadow"
                text={askText}
                onChangeText={setAskText}
                skills={[]}
                onAddSkill={() => {}}
                onRemoveSkill={() => {}}
                onAddFiles={addFiles}
                attachCount={images.length + documents.length}
                canSubmit={canAskSubmit}
                submitting={submitting}
                onSubmit={handleSubmitAsk}
                onCancel={() => setAskOpen(false)}
                placeholder={t('workbench.recipeOverlay.askPlaceholder')}
                idPrefix="ro-ask"
                menuPlacement="above"
                submitLabel={t('workbench.composer.send')}
                submittingLabel={t('workbench.composer.sending')}
                submitTestId="ro-ask-send"
              />
            </div>
          ) : null}
        </div>
      </div>
    </div>
  );
}
