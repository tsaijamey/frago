/**
 * OsV2InlineDecisionCard — L2 单员工看板主舞台就地展开待拍板卡片（模块三）。
 *
 * 严格落实放行单 PM-RELEASE-20261228-OS2-MENU-CREW-L2-1 与 03 号修订报告：
 * - 视觉主角：直接就地展开完整语境摘要、核心待拍板问题、选项与推荐、补充说明输入框、`稍后` / `确认` 与右上 `进入会话 →`；
 * - 零第二真源：优先消费 `modalQueue` 已解析的 `decisionBlock` / `recordId`，缺失时按需走同一只读接口
 *   `/api/workbench/sessions/{sid}/records?tail=true&limit=40` + `extractModalTriggerFromRecords` 解析，
 *   提交统一走 L2 `submitDecisionCard` 通道；
 * - 超长选项保护：选项区设内部柔和滚动上限，底栏操作始终贴底，不把「今日已交付」挤出首屏；
 * - 不可逆选项严格二次确认保护，错误文案走大白话映射绝不裸露技术术语。
 */

import { useEffect, useMemo, useState, type KeyboardEvent } from 'react';
import { useTranslation } from 'react-i18next';
import { AlertTriangle, Check, Loader2 } from 'lucide-react';
import type { WorkbenchSession } from '@/hooks/useWorkbenchSessions';
import type { WorkbenchRecord } from '@/hooks/useWorkbenchRecords';
import { useSessionLedgerStore } from '@/stores/sessionLedgerStore';
import { submitDecisionCard } from '@/commands/sessionCommands';
import {
  composeAnswer,
  isMany,
  loadYaml,
  yamlNow,
  type DecisionBlock,
} from '@/utils/decisionBlock';
import {
  extractModalTriggerFromRecords,
  type EmployeeModalQueueItem,
} from '@/utils/employeeModalQueue';
import { humanizeModalSubmitError } from '@/components/employees/EmployeeInteractiveModal';
import { mapIntentErrorCodeToCopy } from '@/utils/workbenchNoticeCopy';
import { sanitizeDiagnosticText } from '@/ontology/runtime';
import { shortAge } from '@/components/sessionWorkbench/SessionItem';
import { activityTs } from '@/hooks/useWorkbenchSessions';
import { cleanV2SessionTitle } from './osV2Logic';

const API_BASE_URL = import.meta.env.VITE_API_URL || '';

export interface OsV2InlineDecisionCardProps {
  session: WorkbenchSession;
  /** 若外层 modalQueue 已为该会话解析出卡片块，0ms 直接透传复用。 */
  prefetchedItem?: EmployeeModalQueueItem | null;
  /** 当同时存在多条待拍板时由外层传入的展开位置，如 { current: 1, total: 2 }。 */
  position?: { current: number; total: number } | null;
  onOpenSession: (sessionId: string, session?: WorkbenchSession) => void;
  onLater?: (sessionId: string) => void;
  onSubmitted?: (sessionId: string) => void;
}

/** 从记录尾部提炼 1–2 行可读语境摘要（去除 answer-needed-by-human 代码块本身，叠加二次脱敏防凭据回显）。 */
function extractContextSummary(
  records: readonly WorkbenchRecord[],
  block: DecisionBlock | null,
  session: WorkbenchSession
): string {
  const fromBlock = (block?.why ?? block?.changes ?? '').trim();
  if (fromBlock) return sanitizeDiagnosticText(fromBlock, 160);
  for (let i = records.length - 1; i >= 0; i -= 1) {
    const rec = records[i];
    if (rec.kind === 'agent.say' && typeof rec.payload?.text === 'string') {
      const stripped = rec.payload.text
        .replace(/```answer-needed-by-human[\s\S]*?```/g, '')
        .replace(/[#>*`]/g, '')
        .split('\n')
        .map((line) => line.trim())
        .filter((line) => line.length >= 6);
      if (stripped.length > 0) {
        const joined = stripped.slice(0, 2).join(' ');
        return sanitizeDiagnosticText(joined, 160);
      }
    }
  }
  const fallback = (session.digest_stuck || session.digest_done || '').trim();
  return sanitizeDiagnosticText(fallback, 160);
}

export default function OsV2InlineDecisionCard({
  session,
  prefetchedItem = null,
  position = null,
  onOpenSession,
  onLater,
  onSubmitted,
}: OsV2InlineDecisionCardProps) {
  const { t } = useTranslation();

  const [fetchedBlock, setFetchedBlock] = useState<DecisionBlock | null>(null);
  const [fetchedRecordId, setFetchedRecordId] = useState<string | null>(null);
  const [contextSummary, setContextSummary] = useState<string>('');
  const [loadingBlock, setLoadingBlock] = useState<boolean>(
    () => !prefetchedItem?.decisionBlock
  );

  const block: DecisionBlock | null = prefetchedItem?.decisionBlock ?? fetchedBlock;
  const recordId: string | undefined = prefetchedItem?.recordId ?? fetchedRecordId ?? undefined;

  const [selectedKeys, setSelectedKeys] = useState<string[]>([]);
  const [note, setNote] = useState('');
  const [confirmIrreversible, setConfirmIrreversible] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [submittedSummary, setSubmittedSummary] = useState<string | null>(null);
  const [submitError, setSubmitError] = useState<string | null>(null);

  // 按需加载或同步账本里的最新待拍板结构块（零重复真源）
  useEffect(() => {
    setSubmittedSummary(null);
    setSubmitError(null);
    setConfirmIrreversible(false);

    if (prefetchedItem?.decisionBlock) {
      setLoadingBlock(false);
      const ledgerRecs =
        useSessionLedgerStore.getState().sessionsById[session.session_id]?.records.items ?? [];
      setContextSummary(extractContextSummary(ledgerRecs, prefetchedItem.decisionBlock, session));
      return;
    }

    const controller = new AbortController();
    let cancelled = false;
    setLoadingBlock(true);

    const resolveBlock = async () => {
      try {
        const yaml = yamlNow() ?? (await loadYaml().catch(() => null));
        if (cancelled) return;

        // 先试内存账本已有尾部记录，命中则零网络请求直出
        const cached =
          useSessionLedgerStore.getState().sessionsById[session.session_id]?.records.items ?? [];
        const owner = {
          employeeId: session.employee_id || '__independent__',
          sourceType: 'employee' as const,
        };
        if (cached.length > 0) {
          const cachedTrig = extractModalTriggerFromRecords({
            session,
            owner,
            records: cached,
            yaml,
          });
          if (cachedTrig?.decisionBlock) {
            setFetchedBlock(cachedTrig.decisionBlock);
            setFetchedRecordId(cachedTrig.recordId ?? null);
            setContextSummary(extractContextSummary(cached, cachedTrig.decisionBlock, session));
            setLoadingBlock(false);
            return;
          }
        }

        const url = `${API_BASE_URL}/api/workbench/sessions/${encodeURIComponent(
          session.session_id
        )}/records?tail=true&limit=40`;
        const res = await fetch(url, { signal: controller.signal });
        if (!res.ok || cancelled) {
          if (!cancelled) {
            setContextSummary((session.digest_stuck || session.digest_done || '').trim());
            setLoadingBlock(false);
          }
          return;
        }
        const body = (await res.json()) as WorkbenchRecord[] | { records?: WorkbenchRecord[] };
        const records = Array.isArray(body)
          ? body
          : Array.isArray(body?.records)
            ? body.records
            : [];
        if (cancelled) return;

        if (records.length > 0) {
          useSessionLedgerStore.getState().applyRecordsSnapshot(session.session_id, records, {
            windowKind: 'partial_probe',
          });
        }
        const trig = extractModalTriggerFromRecords({
          session,
          owner,
          records,
          yaml,
        });
        setFetchedBlock(trig?.decisionBlock ?? null);
        setFetchedRecordId(trig?.recordId ?? null);
        setContextSummary(extractContextSummary(records, trig?.decisionBlock ?? null, session));
      } catch {
        if (!cancelled) {
          setContextSummary((session.digest_stuck || session.digest_done || '').trim());
        }
      } finally {
        if (!cancelled) setLoadingBlock(false);
      }
    };

    void resolveBlock();

    return () => {
      cancelled = true;
      controller.abort();
    };
  }, [session.session_id, prefetchedItem]);

  // 卡片块就绪时自动预选推荐项（或首个单选项）与预填草稿
  useEffect(() => {
    setConfirmIrreversible(false);
    setSubmitError(null);
    if (!block) {
      setSelectedKeys([]);
      setNote('');
      return;
    }
    setNote(block.draft ?? '');
    if (block.options.length > 0 && !isMany(block)) {
      const rec = block.options.find((o) => o.recommended) ?? block.options[0];
      setSelectedKeys(rec ? [rec.key] : []);
    } else {
      setSelectedKeys([]);
    }
  }, [block, session.session_id]);

  const multiSelect = block ? isMany(block) : false;
  const title = cleanV2SessionTitle(session);
  const ageLabel = shortAge(activityTs(session));

  const kindLabel = useMemo(() => {
    if (!block) return t('osV2.l2.decisionKindPending');
    switch (block.type) {
      case 'single-choice':
        return t('osV2.l2.decisionKindSingle');
      case 'multi-choice':
        return t('osV2.l2.decisionKindMulti');
      case 'text-answer':
        return t('osV2.l2.decisionKindText');
      default:
        return block.multi
          ? t('osV2.l2.decisionKindMulti')
          : t('osV2.l2.decisionKindChoiceText');
    }
  }, [block, t]);

  const pickedOptions = useMemo(
    () => (block ? block.options.filter((o) => selectedKeys.includes(o.key)) : []),
    [block, selectedKeys]
  );

  const hasIrreversiblePick = pickedOptions.some((o) => !o.reversible);

  const canSubmit = useMemo(() => {
    if (submitting || submittedSummary) return false;
    if (!block) return note.trim().length > 0;
    if (block.type === 'text-answer') return note.trim().length > 0;
    return pickedOptions.length > 0 || note.trim().length > 0;
  }, [submitting, submittedSummary, block, pickedOptions.length, note]);

  const toggleOption = (key: string) => {
    if (submitting || submittedSummary) return;
    setConfirmIrreversible(false);
    setSubmitError(null);
    if (multiSelect) {
      setSelectedKeys((prev) =>
        prev.includes(key) ? prev.filter((k) => k !== key) : [...prev, key]
      );
    } else {
      setSelectedKeys([key]);
    }
  };

  const handleSubmit = async (confirmedIrreversible = false) => {
    if (!canSubmit) return;
    if (hasIrreversiblePick && !confirmedIrreversible && !confirmIrreversible) {
      setConfirmIrreversible(true);
      return;
    }

    const trimmedNote = note.trim();
    const answerText = block
      ? composeAnswer(block, pickedOptions, trimmedNote)
      : trimmedNote;

    setSubmitting(true);
    setSubmitError(null);
    try {
      const res = await submitDecisionCard({
        sessionId: session.session_id,
        text: answerText,
        source: 'card',
        recordId,
        cardSessionId: session.session_id,
        wait: false,
      });
      if (res.outcome === 'failed') {
        throw new Error(mapIntentErrorCodeToCopy(t, res.errorCode));
      }
      if (res.outcome === 'reconcile_offline') {
        throw new Error(t('workbench.notice.offlineReconciling'));
      }
      const summary =
        pickedOptions.length > 0
          ? pickedOptions.map((o) => o.key).join(' / ')
          : t('osV2.l2.decisionSubmitted');
      setSubmittedSummary(summary);
      setConfirmIrreversible(false);
      onSubmitted?.(session.session_id);
    } catch (err) {
      setSubmitError(humanizeModalSubmitError(err));
    } finally {
      setSubmitting(false);
    }
  };

  const onInputKeyDown = (e: KeyboardEvent<HTMLInputElement>) => {
    if (e.key === 'Enter' && !e.nativeEvent.isComposing) {
      e.preventDefault();
      void handleSubmit();
    }
  };

  const submitLabel = useMemo(() => {
    if (submitting) return t('osV2.l2.decisionSubmitting');
    if (confirmIrreversible) return t('osV2.l2.decisionConfirmIrreversible');
    if (pickedOptions.length === 1) {
      return t('osV2.l2.decisionConfirmPick', { keys: pickedOptions[0].key });
    }
    if (pickedOptions.length > 1) {
      return t('osV2.l2.decisionConfirmCount', { n: pickedOptions.length });
    }
    return t('osV2.l2.decisionConfirm');
  }, [submitting, confirmIrreversible, pickedOptions, t]);

  return (
    <div
      className={`v2-l2-dcard${submittedSummary ? ' is-submitted' : ''}`}
      data-testid={`v2-l2-decision-card-${session.session_id}`}
      data-session-id={session.session_id}
    >
      {/* 卡片顶栏：类型标 + 会话标题 + 时长 + 右上「进入会话 →」 */}
      <div className="v2-l2-dcard-top">
        <div className="v2-l2-dcard-meta">
          <span className="v2-l2-dkind">{kindLabel}</span>
          <span className="v2-l2-dtitle" title={title}>
            {title}
          </span>
          {ageLabel ? <span className="v2-l2-dage">{ageLabel}</span> : null}
          {position && position.total > 1 ? (
            <span className="v2-l2-dpos" data-testid="v2-l2-decision-pos">
              {t('osV2.l2.decisionExpandedPos', {
                cur: position.current,
                total: position.total,
              })}
            </span>
          ) : null}
        </div>

        <button
          type="button"
          className="v2-l2-open-btn"
          data-testid={`v2-l2-decision-open-${session.session_id}`}
          onClick={() => onOpenSession(session.session_id, session)}
        >
          {t('osV2.l2.decisionOpenSession')}
        </button>
      </div>

      {/* 语境摘要（1–2 行，避免空白或大段聊天搬家） */}
      {contextSummary ? <div className="v2-l2-dctx">{contextSummary}</div> : null}

      {submittedSummary ? (
        <div className="v2-l2-dsubmitted" data-testid="v2-l2-decision-submitted">
          <Check size={14} strokeWidth={2.2} />
          <span>{t('osV2.l2.decisionSubmitted')}</span>
        </div>
      ) : loadingBlock && !block ? (
        <div className="v2-l2-dloading">
          <Loader2 size={14} className="cs-spin" />
          <span>{t('osV2.l2.decisionLoading')}</span>
        </div>
      ) : (
        <>
          {block?.question ? <div className="v2-l2-dq">{block.question}</div> : null}

          {block && block.options.length > 0 ? (
            <div
              className={`v2-l2-dopts${block.options.length >= 4 ? ' is-scrollable' : ''}`}
              role={multiSelect ? 'group' : 'radiogroup'}
            >
              {block.options.map((opt) => {
                const selected = selectedKeys.includes(opt.key);
                const warnConfirm = confirmIrreversible && selected && !opt.reversible;
                return (
                  <button
                    key={opt.key}
                    type="button"
                    className={`v2-l2-dopt${selected ? ' is-selected' : ''}${
                      warnConfirm ? ' is-warn' : ''
                    }`}
                    data-testid={`v2-l2-dopt-${opt.key}`}
                    data-selected={selected ? 'true' : 'false'}
                    disabled={submitting}
                    onClick={() => toggleOption(opt.key)}
                  >
                    <span className="v2-l2-dopt-key">{opt.key}</span>
                    <span className="v2-l2-dopt-body">
                      <span className="v2-l2-dopt-t">
                        <span>{opt.label}</span>
                        {opt.recommended ? (
                          <span className="v2-l2-dopt-rec">
                            {t('osV2.l2.decisionRecommended')}
                          </span>
                        ) : null}
                        {!opt.reversible ? (
                          <span className="v2-l2-dopt-irr">
                            {t('osV2.l2.decisionIrreversible')}
                          </span>
                        ) : null}
                      </span>
                      {opt.effect ? (
                        <span className="v2-l2-dopt-eff">{opt.effect}</span>
                      ) : null}
                    </span>
                  </button>
                );
              })}
            </div>
          ) : !block ? (
            <div className="v2-l2-dctx">{t('osV2.l2.decisionFallbackSummary')}</div>
          ) : null}

          {block?.type === 'text-answer' && block.suggestions.length > 0 ? (
            <div className="v2-l2-dsuggestions">
              {block.suggestions.map((sug, idx) => (
                <button
                  key={idx}
                  type="button"
                  className="v2-l2-dsug-chip"
                  onClick={() => setNote(sug)}
                >
                  {sug}
                </button>
              ))}
            </div>
          ) : null}

          {submitError ? (
            <div className="v2-l2-derror" role="alert">
              <AlertTriangle size={13} strokeWidth={2} />
              <span>{submitError}</span>
            </div>
          ) : null}

          {/* 固定贴底操作条：补充说明 + 稍后 + 确认 */}
          <div className="v2-l2-dfoot">
            <input
              type="text"
              className="v2-l2-dnote"
              value={note}
              disabled={submitting}
              onChange={(e) => {
                setNote(e.target.value);
                setSubmitError(null);
              }}
              onKeyDown={onInputKeyDown}
              placeholder={
                !block || block.type === 'text-answer'
                  ? t('osV2.l2.decisionTextPlaceholder')
                  : t('osV2.l2.decisionNotePlaceholder')
              }
              data-testid={`v2-l2-dnote-${session.session_id}`}
            />
            {onLater ? (
              <button
                type="button"
                className="v2-l2-later-btn"
                data-testid={`v2-l2-dlater-${session.session_id}`}
                disabled={submitting}
                onClick={() => onLater(session.session_id)}
              >
                {t('osV2.l2.decisionLater')}
              </button>
            ) : null}
            <button
              type="button"
              className={`v2-l2-submit-btn${confirmIrreversible ? ' is-warn' : ''}`}
              data-testid={`v2-l2-dsubmit-${session.session_id}`}
              disabled={!canSubmit}
              onClick={() => void handleSubmit(confirmIrreversible)}
            >
              {submitLabel}
            </button>
          </div>
        </>
      )}
    </div>
  );
}
