/**
 * useSendToSession — L1 输入框草稿瞬态适配层（PM-RELEASE-20261216-SESSION-LEDGER-3 Gate 4A）。
 *
 * 严格遵循四层垂直清退纪律：
 * - L1 仅保留未提交草稿瞬态（text / images / documents / skills / employees / quotes / 暂存失败负载）；
 * - 物理清零局部 `sending` 状态与 20 秒 `CONFIRM_WINDOW_MS` 硬猜计时器；
 * - 全部发送、打断发送与卡片直发均路由至 L2 `sessionCommands`（存活锁脱离 React 生命周期）；
 * - 错误文案统一由 L1 展示边界按结构化 `IntentErrorCode` 映射大白话，严禁暴露 HTTP 状态码（R3-C5）。
 */

import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import i18n from '@/i18n';
import {
  interruptSendSessionMessage,
  sendSessionMessage,
} from '@/commands/sessionCommands';
import { isIntentActive } from '@/ontology/runtime';
import {
  MAX_ATTACHMENTS,
  useAttachments,
  type AttachedDoc,
  type AttachedImage,
} from '@/hooks/useAttachments';
import {
  selectLatestFailedIntent,
  selectSessionSending,
} from '@/selectors/sessionWorkbenchSelectors';
import { useSessionLedgerStore } from '@/stores/sessionLedgerStore';
import type { EmployeeItem, RecipeItem, SkillItem } from '@/types/api';
import {
  serializeQuotesWithPrompt,
  type ComposerQuoteItem,
} from '@/utils/textQuoteBlocks';
import { mapIntentErrorCodeToCopy } from '@/utils/workbenchNoticeCopy';

export { MAX_ATTACHMENTS };
export type { AttachedDoc, AttachedImage };

const API_BASE_URL = import.meta.env.VITE_API_URL || '';

export interface SendResult {
  sid: string;
  status: string;
  text: string;
  block_reason?: string | null;
  queue_suspended?: boolean;
  abort_epoch?: number;
}

export interface InterruptSendResult {
  sid: string;
  status: string;
  mode: string;
  interrupted: boolean;
  abort_epoch: number;
  preserved_queue_count: number;
  queue_suspended: boolean;
  block_reason?: string | null;
}

export interface SendToSessionState {
  text: string;
  setText: (value: string) => void;
  images: AttachedImage[];
  documents: AttachedDoc[];
  addFiles: (files: FileList | File[]) => Promise<void>;
  removeImage: (id: string) => void;
  removeDocument: (id: string) => void;
  restoreAttachments: (images: AttachedImage[], documents: AttachedDoc[]) => void;
  skills: SkillItem[];
  addSkill: (skill: SkillItem) => void;
  removeSkill: (name: string) => void;
  employees: EmployeeItem[];
  addEmployee: (employee: EmployeeItem) => void;
  removeEmployee: (id: string) => void;
  recipes: RecipeItem[];
  addRecipe: (recipe: RecipeItem) => void;
  removeRecipe: (name: string) => void;
  quotes: ComposerQuoteItem[];
  addQuote: (
    text: string,
    sourceMarkId?: string,
    options?: { note?: string; sourceFile?: string }
  ) => string | null;
  updateQuoteNote: (id: string, note: string) => void;
  removeQuote: (id: string) => void;
  removeQuoteByMarkId: (markId: string) => void;
  clearQuotes: () => void;
  sending: boolean;
  error: string | null;
  serverBlockReason: string | null;
  canSend: boolean;
  send: (options?: { wait?: boolean }) => Promise<void>;
  interruptSend: () => Promise<boolean>;
  retry: () => Promise<void>;
  sendText: (text: string) => Promise<void>;
  held: boolean;
}

interface OutboundPayload {
  text: string;
  rawText: string;
  quotes: ComposerQuoteItem[];
  images: AttachedImage[];
  documents: AttachedDoc[];
  skills: SkillItem[];
  employees: EmployeeItem[];
  recipes: RecipeItem[];
}

export function prependRecipeReferences(text: string, recipes: RecipeItem[]): string {
  if (!recipes.length) return text;
  const refs = recipes
    .map((r) => `#${r.name}${r.has_page ? ' (UI)' : ''}`)
    .join(', ');
  const header = `[frago-recipe-ref: ${refs}]`;
  return text ? `${header}\n${text}` : header;
}

export async function sendToSession(
  sessionId: string,
  text: string,
  images: string[],
  documents: { name: string; data: string }[] = [],
  skills: string[] = [],
  employees: string[] = [],
  options: { wait?: boolean } = {}
): Promise<SendResult> {
  const res = await fetch(
    `${API_BASE_URL}/api/workbench/sessions/${encodeURIComponent(sessionId)}/send`,
    {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        text,
        images,
        documents,
        skills,
        ...(employees.length ? { employees } : {}),
        ...(options.wait === false ? { wait: false } : {}),
      }),
    }
  );
  if (!res.ok) {
    throw new Error(i18n.t('workbench.errors.sendFailed'));
  }
  return (await res.json()) as SendResult;
}

export async function interruptSendToSession(
  sessionId: string,
  text: string,
  images: string[] = [],
  documents: { name: string; data: string }[] = [],
  skills: string[] = [],
  employees: string[] = []
): Promise<InterruptSendResult> {
  const res = await fetch(
    `${API_BASE_URL}/api/workbench/sessions/${encodeURIComponent(sessionId)}/interrupt-send`,
    {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        text,
        images,
        documents,
        skills,
        ...(employees.length ? { employees } : {}),
      }),
    }
  );
  if (!res.ok) {
    throw new Error(i18n.t('workbench.errors.sendFailed'));
  }
  return (await res.json()) as InterruptSendResult;
}

export interface UseSendToSessionOptions {
  enabled?: boolean;
  onSendStart?: (text: string, attachments: number, skills?: string[]) => string | void;
  onIntentCreated?: (clientIntentId: string, text: string) => void;
  onSent?: (outboundId?: string) => void | Promise<void>;
  onSendFailed?: (outboundId?: string) => void;
  onQueued?: (outboundId?: string) => void;
  onInterruptSent?: () => void | Promise<void>;
  deliveredAt?: number | null;
}

export function useSendToSession(
  sessionId: string | null,
  {
    enabled = true,
    onSendStart,
    onIntentCreated,
    onSent,
    onSendFailed,
    onQueued,
    onInterruptSent,
    deliveredAt = null,
  }: UseSendToSessionOptions = {}
): SendToSessionState {
  const [text, setText] = useState('');
  const [skills, setSkills] = useState<SkillItem[]>([]);
  const [employees, setEmployees] = useState<EmployeeItem[]>([]);
  const [recipes, setRecipes] = useState<RecipeItem[]>([]);
  const [quotes, setQuotes] = useState<ComposerQuoteItem[]>([]);
  const quoteIdSeq = useRef(0);
  const { images, documents, addFiles, removeImage, removeDocument, clear, restore } =
    useAttachments();

  const [serverBlockReason, setServerBlockReason] = useState<string | null>(null);
  const [failedState, setFailedState] = useState<{
    sessionId: string;
    intentId?: string;
    payload: OutboundPayload;
    restoredToBox: boolean;
  } | null>(null);
  const handledFailedIntentIdRef = useRef<string | null>(null);

  const ledgerEntry = useSessionLedgerStore((state) =>
    sessionId ? state.sessionsById[sessionId] : undefined
  );
  const sending = useMemo(() => selectSessionSending(ledgerEntry), [ledgerEntry]);
  const latestFailedIntent = useMemo(() => selectLatestFailedIntent(ledgerEntry), [ledgerEntry]);

  const error = useMemo(() => {
    if (!latestFailedIntent || latestFailedIntent.kind !== 'outbound') return null;
    return mapIntentErrorCodeToCopy(i18n.t.bind(i18n), latestFailedIntent.errorCode);
  }, [latestFailedIntent]);

  // 仅当失败发生时输入框本就非空（未能退回输入框而改由 held 暂存）时，held 才为 true
  const heldPayload =
    failedState && failedState.sessionId === sessionId && !failedState.restoredToBox
      ? failedState.payload
      : null;

  const currentSessionId = useRef<string | null>(sessionId);
  currentSessionId.current = sessionId;

  const boxEmpty = useRef(true);
  boxEmpty.current =
    !text &&
    quotes.length === 0 &&
    images.length === 0 &&
    documents.length === 0 &&
    skills.length === 0 &&
    employees.length === 0 &&
    recipes.length === 0;

  const mounted = useRef(true);
  const onSentRef = useRef(onSent);
  onSentRef.current = onSent;
  const onSendStartRef = useRef(onSendStart);
  onSendStartRef.current = onSendStart;
  const onIntentCreatedRef = useRef(onIntentCreated);
  onIntentCreatedRef.current = onIntentCreated;
  const onSendFailedRef = useRef(onSendFailed);
  onSendFailedRef.current = onSendFailed;
  const onQueuedRef = useRef(onQueued);
  onQueuedRef.current = onQueued;
  const onInterruptSentRef = useRef(onInterruptSent);
  onInterruptSentRef.current = onInterruptSent;

  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);

  // 通知 L3 账本当前会话是否存在未提交草稿，用于跨午夜 GC 的 pinned_active 保活豁免
  const hasDraft = Boolean(
    text.trim() ||
      quotes.length > 0 ||
      images.length > 0 ||
      documents.length > 0 ||
      skills.length > 0 ||
      employees.length > 0 ||
      recipes.length > 0
  );
  useEffect(() => {
    if (!sessionId) return;
    useSessionLedgerStore.getState().setSessionHasDraft(sessionId, hasDraft);
  }, [sessionId, hasDraft]);

  // 换会话时收走上一场未提交草稿（新建认领空窗期 sessionId null -> 真编号保留草稿）
  const prevSessionIdRef = useRef<string | null>(sessionId);
  useEffect(() => {
    const prevSid = prevSessionIdRef.current;
    prevSessionIdRef.current = sessionId;
    const promotedFromLaunch = prevSid === null && sessionId !== null;
    currentSessionId.current = sessionId;
    if (!promotedFromLaunch) {
      setText('');
      setSkills([]);
      setEmployees([]);
      setRecipes([]);
      setQuotes([]);
      clear();
    }
    setServerBlockReason(null);
    setFailedState(null);
    handledFailedIntentIdRef.current = null;
  }, [sessionId, clear]);

  // 尊重外部传入的 deliveredAt 放行信号（兼容组件独立渲染与记录流直驱送达）
  const lastDeliveredAtRef = useRef<number | null>(deliveredAt);
  useEffect(() => {
    if (!sessionId || !deliveredAt || deliveredAt === lastDeliveredAtRef.current) {
      lastDeliveredAtRef.current = deliveredAt;
      return;
    }
    lastDeliveredAtRef.current = deliveredAt;
    const store = useSessionLedgerStore.getState();
    const entry = store.sessionsById[sessionId];
    if (!entry) return;
    for (const it of entry.optimistic) {
      if (it.kind === 'outbound' && isIntentActive(it)) {
        store.transitionOptimisticIntent(sessionId, it.clientIntentId, 'settled', {
          nowMs: deliveredAt,
        });
      }
    }
  }, [sessionId, deliveredAt]);

  // P0-2 修复：当 45s 假死一键核对或刷新冷接续在外部将 outbound 判为 failed 时，
  // 自动把原草稿回填空输入框或转存 heldPayload，确保草稿一个字不丢且「重试」按钮立即可用。
  useEffect(() => {
    if (!sessionId || !latestFailedIntent || latestFailedIntent.kind !== 'outbound') return;
    if (handledFailedIntentIdRef.current === latestFailedIntent.clientIntentId) return;
    handledFailedIntentIdRef.current = latestFailedIntent.clientIntentId;
    const failedText = latestFailedIntent.text ?? '';
    if (!failedText.trim()) return;
    const syntheticPayload: OutboundPayload = {
      text: failedText,
      rawText: failedText,
      quotes: [],
      images: [],
      documents: [],
      skills: [],
      employees: [],
      recipes: [],
    };
    if (boxEmpty.current) {
      setText(failedText);
      setFailedState({
        sessionId,
        intentId: latestFailedIntent.clientIntentId,
        payload: syntheticPayload,
        restoredToBox: true,
      });
    } else {
      setFailedState({
        sessionId,
        intentId: latestFailedIntent.clientIntentId,
        payload: syntheticPayload,
        restoredToBox: false,
      });
    }
  }, [sessionId, latestFailedIntent]);

  const addSkill = useCallback((skill: SkillItem) => {
    setSkills((prev) => (prev.some((s) => s.name === skill.name) ? prev : [...prev, skill]));
  }, []);
  const removeSkill = useCallback((name: string) => {
    setSkills((prev) => prev.filter((s) => s.name !== name));
  }, []);
  const addEmployee = useCallback((employee: EmployeeItem) => {
    setEmployees((prev) =>
      prev.some((e) => e.member_post_id === employee.member_post_id) ? prev : [...prev, employee]
    );
  }, []);
  const removeEmployee = useCallback((id: string) => {
    setEmployees((prev) => prev.filter((e) => e.member_post_id !== id));
  }, []);
  const addRecipe = useCallback((recipe: RecipeItem) => {
    setRecipes((prev) => (prev.some((r) => r.name === recipe.name) ? prev : [...prev, recipe]));
  }, []);
  const removeRecipe = useCallback((name: string) => {
    setRecipes((prev) => prev.filter((r) => r.name !== name));
  }, []);
  const addQuote = useCallback(
    (
      rawQuote: string,
      sourceMarkId?: string,
      options?: { note?: string; sourceFile?: string }
    ): string | null => {
      const trimmed = rawQuote.trim();
      if (!trimmed) return null;
      const normalizedNote = options?.note !== undefined ? options.note : undefined;
      const normalizedSourceFile = options?.sourceFile?.trim() || undefined;
      const newId = `q_${Date.now()}_${(quoteIdSeq.current += 1)}`;
      let resolvedId = newId;
      setQuotes((prev) => {
        if (sourceMarkId) {
          const existing = prev.find((q) => q.sourceMarkId === sourceMarkId);
          if (existing) {
            resolvedId = existing.id;
            if (normalizedNote && !existing.note?.trim()) {
              return prev.map((q) =>
                q.id === existing.id ? { ...q, note: normalizedNote } : q
              );
            }
            return prev;
          }
        }
        const nextItem: ComposerQuoteItem = {
          id: newId,
          text: trimmed,
          ...(normalizedNote !== undefined ? { note: normalizedNote } : {}),
          ...(sourceMarkId ? { sourceMarkId } : {}),
          ...(normalizedSourceFile ? { sourceFile: normalizedSourceFile } : {}),
        };
        return [...prev, nextItem];
      });
      return resolvedId;
    },
    []
  );
  const updateQuoteNote = useCallback((id: string, note: string) => {
    setQuotes((prev) => prev.map((q) => (q.id === id ? { ...q, note } : q)));
  }, []);
  const removeQuote = useCallback((id: string) => {
    setQuotes((prev) => prev.filter((q) => q.id !== id));
  }, []);
  const removeQuoteByMarkId = useCallback((markId: string) => {
    setQuotes((prev) => prev.filter((q) => q.sourceMarkId !== markId));
  }, []);
  const clearQuotes = useCallback(() => {
    setQuotes([]);
  }, []);

  const body = text.trim();
  const canSend =
    Boolean(enabled && sessionId) &&
    !sending &&
    (!!body ||
      quotes.length > 0 ||
      images.length > 0 ||
      documents.length > 0 ||
      skills.length > 0 ||
      employees.length > 0 ||
      recipes.length > 0 ||
      heldPayload !== null);

  const giveBack = useCallback(
    (
      targetSessionId: string,
      payload: OutboundPayload,
      outboundId?: string,
      intentId?: string
    ) => {
      if (!mounted.current || currentSessionId.current !== targetSessionId) return;
      if (intentId) {
        handledFailedIntentIdRef.current = intentId;
      }
      const restoredToBox = boxEmpty.current;
      if (restoredToBox) {
        setText(payload.rawText);
        setQuotes(payload.quotes);
        setSkills(payload.skills);
        setEmployees(payload.employees);
        setRecipes(payload.recipes);
        restore(payload.images, payload.documents);
        setFailedState({ sessionId: targetSessionId, intentId, payload, restoredToBox: true });
      } else {
        setFailedState({ sessionId: targetSessionId, intentId, payload, restoredToBox: false });
      }
      onSendFailedRef.current?.(outboundId);
    },
    [restore]
  );

  const dispatch = useCallback(
    async (
      payload: OutboundPayload,
      options: { wait?: boolean; kind?: 'outbound' | 'decision_answer'; source?: 'composer' | 'card' } = {}
    ) => {
      if (!sessionId) return;
      const targetSessionId = sessionId;
      setServerBlockReason(null);
      const attachments = payload.images.length + payload.documents.length;
      const skillNames = payload.skills.map((s) => s.name);
      let hookOutboundId: string | undefined;

      const result = await sendSessionMessage({
        sessionId: targetSessionId,
        text: payload.text,
        images: payload.images.map((im) => im.dataUrl),
        documents: payload.documents.map((d) => ({ name: d.name, data: d.dataUrl })),
        skills: skillNames,
        employees: payload.employees.map((e) => e.member_post_id),
        wait: options.wait,
        kind: options.kind ?? 'outbound',
        source: options.source ?? 'composer',
        onIntentCreated: (clientIntentId) => {
          onIntentCreatedRef.current?.(clientIntentId, payload.text);
          hookOutboundId =
            (skillNames.length
              ? onSendStartRef.current?.(payload.text, attachments, skillNames)
              : onSendStartRef.current?.(payload.text, attachments)) || clientIntentId;
        },
      });

      const resolvedOutboundId = hookOutboundId ?? result.clientIntentId;
      if (!mounted.current || currentSessionId.current !== targetSessionId) return;
      setServerBlockReason(result.blockReason ?? null);

      if (result.outcome === 'failed') {
        giveBack(targetSessionId, payload, resolvedOutboundId, result.clientIntentId);
        return;
      }

      if (result.outcome === 'accepted_queued') {
        setFailedState(null);
        onQueuedRef.current?.(resolvedOutboundId);
        await onSentRef.current?.(resolvedOutboundId);
        return;
      }

      if (result.outcome === 'settled') {
        setFailedState(null);
        await onSentRef.current?.(resolvedOutboundId);
      }
    },
    [sessionId, giveBack]
  );

  const send = useCallback(
    async (options?: { wait?: boolean }) => {
      if (!enabled || !sessionId || sending) return;
      const rawText = text.trim();
      const serializedText = prependRecipeReferences(
        serializeQuotesWithPrompt(quotes, rawText),
        recipes
      );
      const payload: OutboundPayload = {
        text: serializedText,
        rawText,
        quotes,
        images,
        documents,
        skills,
        employees,
        recipes,
      };
      const hasContent =
        Boolean(payload.text) ||
        payload.quotes.length > 0 ||
        payload.images.length > 0 ||
        payload.documents.length > 0 ||
        payload.skills.length > 0 ||
        payload.employees.length > 0 ||
        payload.recipes.length > 0;
      if (!hasContent) {
        if (heldPayload) {
          const retryPayload = heldPayload;
          setFailedState(null);
          await dispatch(retryPayload, options);
        }
        return;
      }
      setText('');
      setQuotes([]);
      setSkills([]);
      setEmployees([]);
      setRecipes([]);
      clear();
      boxEmpty.current = true;
      await dispatch(payload, options);
    },
    [
      enabled,
      sessionId,
      sending,
      heldPayload,
      text,
      quotes,
      images,
      documents,
      skills,
      employees,
      recipes,
      clear,
      dispatch,
    ]
  );

  const interruptSend = useCallback(async (): Promise<boolean> => {
    if (!enabled || !sessionId || sending) return false;
    const rawText = text.trim();
    const serializedText = prependRecipeReferences(
      serializeQuotesWithPrompt(quotes, rawText),
      recipes
    );
    const payload: OutboundPayload = {
      text: serializedText,
      rawText,
      quotes,
      images,
      documents,
      skills,
      employees,
      recipes,
    };
    const hasContent =
      Boolean(payload.text) ||
      payload.quotes.length > 0 ||
      payload.images.length > 0 ||
      payload.documents.length > 0 ||
      payload.skills.length > 0 ||
      payload.employees.length > 0 ||
      payload.recipes.length > 0;
    if (!hasContent) return false;

    const targetSessionId = sessionId;
    setServerBlockReason(null);
    const attachments = payload.images.length + payload.documents.length;
    const skillNames = payload.skills.map((s) => s.name);
    const hookOutboundId =
      (skillNames.length
        ? onSendStartRef.current?.(payload.text, attachments, skillNames)
        : onSendStartRef.current?.(payload.text, attachments)) || undefined;

    setText('');
    setQuotes([]);
    setSkills([]);
    setEmployees([]);
    setRecipes([]);
    clear();
    boxEmpty.current = true;

    const result = await interruptSendSessionMessage({
      sessionId: targetSessionId,
      text: payload.text,
      images: payload.images.map((im) => im.dataUrl),
      documents: payload.documents.map((d) => ({ name: d.name, data: d.dataUrl })),
      skills: skillNames,
      employees: payload.employees.map((e) => e.member_post_id),
    });

    if (!mounted.current || currentSessionId.current !== targetSessionId) return false;
    setServerBlockReason(result.blockReason ?? null);
    if (!result.ok) {
      giveBack(targetSessionId, payload, hookOutboundId);
      return false;
    }
    setFailedState(null);
    await onInterruptSentRef.current?.();
    await onSentRef.current?.(hookOutboundId);
    return true;
  }, [
    enabled,
    sessionId,
    sending,
    text,
    quotes,
    images,
    documents,
    skills,
    employees,
    recipes,
    clear,
    giveBack,
  ]);

  const retry = useCallback(async () => {
    if (!enabled || !sessionId || sending) return;
    if (heldPayload) {
      const retryPayload = heldPayload;
      setFailedState(null);
      await dispatch(retryPayload);
      return;
    }
    await send();
  }, [enabled, sessionId, sending, heldPayload, dispatch, send]);

  const sendText = useCallback(
    async (value: string) => {
      const clean = value.trim();
      if (!enabled || !sessionId || !clean) return;
      await dispatch({
        text: clean,
        rawText: clean,
        quotes: [],
        images: [],
        documents: [],
        skills: [],
        employees: [],
        recipes: [],
      });
    },
    [enabled, sessionId, dispatch]
  );

  return {
    text,
    setText,
    images,
    documents,
    addFiles,
    removeImage,
    removeDocument,
    restoreAttachments: restore,
    skills,
    addSkill,
    removeSkill,
    employees,
    addEmployee,
    removeEmployee,
    recipes,
    addRecipe,
    removeRecipe,
    quotes,
    addQuote,
    updateQuoteNote,
    removeQuote,
    removeQuoteByMarkId,
    clearQuotes,
    sending,
    error,
    serverBlockReason,
    canSend,
    send,
    interruptSend,
    retry,
    sendText,
    held: heldPayload !== null,
  };
}
