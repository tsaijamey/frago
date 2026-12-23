/**
 * CoaxialDispatchSlot — 输入区上方同轴「运行中子会话清单」状态胶囊 + 向上展开只读抽屉（方案 A）。
 *
 * 严格落实 PM-RELEASE-20261223-DISPATCH-CARD-AND-STATE-1 与视觉红线：
 * 1. 空态严格 0px 隐藏（active_count === 0 且 inbox.count === 0）；
 * 2. 与既有 CallbackInboxSlot 同轴合并为单条状态栏，绝不上下叠出双横条；
 *    当仅有待并入回执且无在途派遣时，无缝委托既有 CallbackInboxSlot（100% 向后兼容）；
 * 3. 挂待拍板决策卡时自动降噪为透明低扰动单行提示（.is-holding），绝不抢焦点；
 * 4. 展开抽屉按 等拍板/卡滞 -> 运行中 -> 已完结待并入 优先分组，支持定位派遣卡、跳入子会话与二次确认停止。
 */

import { useEffect, useMemo, useState } from 'react';
import { useTranslation } from 'react-i18next';
import {
  ArrowRight,
  ArrowUp,
  ChevronDown,
  ChevronRight,
  MoreHorizontal,
  Terminal,
} from 'lucide-react';
import EmployeeAvatar from '@/components/employees/EmployeeAvatar';
import {
  partitionActiveDispatches,
  type DispatchRunProjection,
} from '@/ontology/runtime';
import type {
  CallbackInboxItem,
  CallbackInboxSummary,
  SessionDispatchesSummary,
} from '@/types/api';
import {
  formatDispatchDuration,
  formatHarnessDisplayName,
  formatModelDisplayName,
} from '@/utils/dispatchRecords';
import CallbackInboxSlot from './CallbackInboxSlot';

export interface CoaxialDispatchSlotProps {
  dispatches?: SessionDispatchesSummary | null;
  callbackInbox?: CallbackInboxSummary | null;
  holdingByCard?: boolean;
  onLocateDispatch?: (jobId: string) => void;
  onJumpDispatch?: (sessionId: string, dispatch: DispatchRunProjection) => void;
  onStopDispatch?: (dispatch: DispatchRunProjection) => Promise<unknown> | void;
}

function stageBadgeForRow(state: DispatchRunProjection['state']): {
  cls: string;
  labelKey: string;
} {
  switch (state) {
    case 'awaiting_child_decision':
      return { cls: 'st-decision', labelKey: 'workbench.dispatch.state.awaiting_child_decision' };
    case 'stalled':
      return { cls: 'st-stalled', labelKey: 'workbench.dispatch.state.stalled' };
    case 'awaiting_callback_delivery':
      return { cls: 'st-receipt', labelKey: 'workbench.dispatch.state.awaiting_callback_delivery' };
    default:
      return { cls: 'st-running', labelKey: 'workbench.dispatch.state.running' };
  }
}

export default function CoaxialDispatchSlot({
  dispatches = null,
  callbackInbox = null,
  holdingByCard = false,
  onLocateDispatch,
  onJumpDispatch,
  onStopDispatch,
}: CoaxialDispatchSlotProps) {
  const { t } = useTranslation();
  const [expanded, setExpanded] = useState(false);
  const [confirmStopJobId, setConfirmStopJobId] = useState<string | null>(null);
  const [stoppingJobId, setStoppingJobId] = useState<string | null>(null);
  const [nowMs, setNowMs] = useState(() => Date.now());

  const activeItems = useMemo(
    () => (dispatches?.items ?? []).filter((it) => it.awaiting_callback),
    [dispatches?.items]
  );
  const activeCount = activeItems.length > 0 ? activeItems.length : (dispatches?.active_count ?? 0);
  const inboxCount = callbackInbox?.count ?? 0;

  const holding =
    holdingByCard || callbackInbox?.blocked_reason === 'blocked_by_card';

  useEffect(() => {
    if (holding || activeCount <= 0) {
      setExpanded(false);
      setConfirmStopJobId(null);
    }
  }, [holding, activeCount]);

  useEffect(() => {
    if (!expanded || activeCount <= 0) return;
    setNowMs(Date.now());
    const id = setInterval(() => setNowMs(Date.now()), 15_000);
    return () => clearInterval(id);
  }, [expanded, activeCount]);

  const groups = useMemo(() => partitionActiveDispatches(activeItems), [activeItems]);

  const activeJobIdSet = useMemo(() => new Set(activeItems.map((i) => i.job_id)), [activeItems]);
  const extraInboxItems: CallbackInboxItem[] = useMemo(
    () => (callbackInbox?.items ?? []).filter((it) => !activeJobIdSet.has(it.job_id)),
    [callbackInbox?.items, activeJobIdSet]
  );

  // 若仅有回执收件箱且无在途派遣，完整委托既有 CallbackInboxSlot（同轴单栏且 100% 兼容既有单测）
  if (activeCount <= 0) {
    return <CallbackInboxSlot inbox={callbackInbox} holdingByCard={holdingByCard} />;
  }

  const decisionCount =
    groups.attention.filter((i) => i.state === 'awaiting_child_decision').length ||
    (dispatches?.awaiting_decision_count ?? 0);
  const stalledCount =
    groups.attention.filter((i) => i.state === 'stalled').length ||
    (dispatches?.stalled_count ?? 0);

  const pendingReceiptCount = Math.max(
    inboxCount,
    groups.awaitingDelivery.length + extraInboxItems.length,
    dispatches?.awaiting_delivery_count ?? 0
  );

  const handleConfirmStop = async (item: DispatchRunProjection) => {
    if (!onStopDispatch) return;
    setStoppingJobId(item.job_id);
    try {
      await onStopDispatch(item);
    } finally {
      setStoppingJobId(null);
      setConfirmStopJobId(null);
    }
  };

  const renderDispatchRow = (item: DispatchRunProjection) => {
    const badge = stageBadgeForRow(item.state);
    const harnessLabel = formatHarnessDisplayName(item.harness);
    const modelLabel = formatModelDisplayName(item.model, t('workbench.dispatch.defaultModel'));
    const duration = formatDispatchDuration(item.created_at, null, nowMs);
    const isClaiming = !item.session_jump_ready || !item.target_session_id;
    const isDecision = item.state === 'awaiting_child_decision';
    const canStop =
      Boolean(onStopDispatch) &&
      Boolean(item.target_session_id) &&
      (item.state === 'running' ||
        item.state === 'stalled' ||
        item.state === 'awaiting_child_decision');
    const isConfirming = confirmStopJobId === item.job_id;
    const isStopping = stoppingJobId === item.job_id;

    return (
      <div key={item.job_id} data-testid={`rs-row-${item.job_id}`}>
        {isConfirming ? (
          <div className="rs-confirm-bar" data-testid={`rs-stop-confirm-${item.job_id}`}>
            <span>
              {t('workbench.dispatch.drawer.confirmStopText', {
                target:
                  item.clone_label ||
                  (item.employee_id ? `@${item.employee_id}` : item.employee_title || item.job_id),
              })}
            </span>
            <div className="rs-row-acts">
              <button
                type="button"
                className="rs-act-btn is-warn"
                data-testid={`rs-stop-confirm-yes-${item.job_id}`}
                disabled={isStopping}
                onMouseDown={(e) => e.preventDefault()}
                onClick={() => void handleConfirmStop(item)}
              >
                {isStopping
                  ? t('workbench.dispatch.drawer.stopping')
                  : t('workbench.dispatch.drawer.confirmStopBtn')}
              </button>
              <button
                type="button"
                className="rs-act-btn"
                data-testid={`rs-stop-confirm-no-${item.job_id}`}
                disabled={isStopping}
                onMouseDown={(e) => e.preventDefault()}
                onClick={() => setConfirmStopJobId(null)}
              >
                {t('common.cancel')}
              </button>
            </div>
          </div>
        ) : null}

        <div className="rs-row">
          <div className="rs-row-top">
            <div className="rs-row-id">
              {item.kind === 'clone' ? (
                <>
                  {item.employee_id ? (
                    <EmployeeAvatar employeeId={item.employee_id} size={16} />
                  ) : null}
                  <span className="dp-kind is-clone rs-kind-sm">
                    {t('workbench.dispatch.kind.clone')}
                  </span>
                  <span className="rs-row-name">
                    {item.clone_label || item.employee_title || t('workbench.dispatch.kind.clone')}
                  </span>
                </>
              ) : item.kind === 'employee' ? (
                <>
                  {item.employee_id ? (
                    <EmployeeAvatar employeeId={item.employee_id} size={16} />
                  ) : null}
                  <span className="rs-row-name">
                    {item.employee_id
                      ? `@${item.employee_id}`
                      : item.employee_title || t('workbench.dispatch.kind.employee')}
                  </span>
                </>
              ) : (
                <>
                  <span className="dp-worker-ic rs-wic-sm" aria-hidden="true">
                    <Terminal size={10} strokeWidth={2} />
                  </span>
                  <span className="rs-row-name">
                    {item.clone_label || item.employee_title || t('workbench.dispatch.kind.worker')}
                  </span>
                </>
              )}
            </div>

            <span className="rs-row-model" title={`${harnessLabel} · ${modelLabel}`}>
              {harnessLabel} · {modelLabel}
            </span>

            <span className="rs-row-sp" />

            {duration ? <span className="rs-row-time">{duration}</span> : null}

            <span className={`dp-stage ${badge.cls} rs-stage-sm`}>
              <i className="sdot" aria-hidden="true" />
              <span>{t(badge.labelKey)}</span>
            </span>

            <div className="rs-row-acts">
              {onLocateDispatch ? (
                <button
                  type="button"
                  className="rs-act-btn"
                  data-testid={`rs-locate-${item.job_id}`}
                  onMouseDown={(e) => e.preventDefault()}
                  onClick={() => onLocateDispatch(item.job_id)}
                >
                  <span>{t('workbench.dispatch.drawer.locate')}</span>
                  <ArrowUp size={10} aria-hidden="true" />
                </button>
              ) : null}

              {isClaiming ? (
                <button
                  type="button"
                  className="rs-act-btn is-claiming"
                  data-testid={`rs-jump-${item.job_id}`}
                  disabled
                >
                  {t('workbench.dispatch.drawer.claimingShort')}
                </button>
              ) : onJumpDispatch && item.target_session_id ? (
                <button
                  type="button"
                  className={`rs-act-btn ${isDecision ? 'is-warn' : 'is-primary'}`}
                  data-testid={`rs-jump-${item.job_id}`}
                  onMouseDown={(e) => e.preventDefault()}
                  onClick={() => onJumpDispatch(item.target_session_id!, item)}
                >
                  <span>
                    {isDecision
                      ? t('workbench.dispatch.drawer.jumpDecisionShort')
                      : t('workbench.dispatch.drawer.jumpShort')}
                  </span>
                  <ArrowRight size={10} aria-hidden="true" />
                </button>
              ) : null}

              {canStop ? (
                <button
                  type="button"
                  className="rs-act-btn"
                  data-testid={`rs-more-${item.job_id}`}
                  title={t('workbench.dispatch.drawer.stopTooltip')}
                  aria-label={t('workbench.dispatch.drawer.stopTooltip')}
                  onMouseDown={(e) => e.preventDefault()}
                  onClick={() =>
                    setConfirmStopJobId((cur) => (cur === item.job_id ? null : item.job_id))
                  }
                >
                  <MoreHorizontal size={12} aria-hidden="true" />
                </button>
              ) : null}
            </div>
          </div>

          {item.task_summary ? (
            <div className="rs-row-sum" title={item.task_summary}>
              {item.task_summary}
            </div>
          ) : null}
        </div>
      </div>
    );
  };

  // 挂决策卡态汇总补充摘要
  const holdingDetailParts: string[] = [];
  if (decisionCount > 0) {
    holdingDetailParts.push(t('workbench.dispatch.pill.decision', { n: decisionCount }));
  }
  if (stalledCount > 0) {
    holdingDetailParts.push(t('workbench.dispatch.pill.stalled', { n: stalledCount }));
  }
  if (pendingReceiptCount > 0) {
    holdingDetailParts.push(t('workbench.dispatch.pill.receiptShort', { n: pendingReceiptCount }));
  }

  return (
    <div
      id="coaxial-dispatch-slot"
      data-testid="coaxial-dispatch-slot"
      data-count={activeCount}
      data-inbox-count={pendingReceiptCount}
      data-mode={holding ? 'holding' : 'running'}
      className={`rs-slot${holding ? ' is-holding' : ' is-running'}`}
    >
      {expanded ? (
        <div
          id="coaxial-dispatch-drawer"
          data-testid="coaxial-dispatch-drawer"
          role="region"
          aria-label={t('workbench.dispatch.drawer.ariaLabel')}
          className="rs-drawer"
        >
          <div className="rs-drawer-hd">
            <span className="rs-drawer-title">
              {t('workbench.dispatch.drawer.title', { n: activeCount })}
            </span>
            <span className="rs-drawer-sub">
              {t('workbench.dispatch.drawer.subtitle')}
            </span>
            <button
              type="button"
              data-testid="coaxial-dispatch-collapse"
              className="rs-act-btn ml-auto"
              onMouseDown={(e) => e.preventDefault()}
              onClick={() => setExpanded(false)}
            >
              <ChevronDown size={11} aria-hidden="true" />
              <span>{t('workbench.dispatch.drawer.collapse')}</span>
            </button>
          </div>

          <div className="rs-drawer-list">
            {groups.attention.length > 0 ? (
              <div data-testid="rs-group-attention">
                <div className="rs-group-lbl">
                  <span>
                    {t('workbench.dispatch.drawer.groupAttention', { n: groups.attention.length })}
                  </span>
                  <span>{t('workbench.dispatch.drawer.groupAttentionHint')}</span>
                </div>
                {groups.attention.map(renderDispatchRow)}
              </div>
            ) : null}

            {groups.running.length > 0 ? (
              <div data-testid="rs-group-running">
                <div className="rs-group-lbl">
                  <span>
                    {t('workbench.dispatch.drawer.groupRunning', { n: groups.running.length })}
                  </span>
                  <span>{t('workbench.dispatch.drawer.groupRunningHint')}</span>
                </div>
                {groups.running.map(renderDispatchRow)}
              </div>
            ) : null}

            {groups.awaitingDelivery.length > 0 || extraInboxItems.length > 0 ? (
              <div data-testid="rs-group-delivery">
                <div className="rs-group-lbl">
                  <span>
                    {t('workbench.dispatch.drawer.groupDelivery', {
                      n: groups.awaitingDelivery.length + extraInboxItems.length,
                    })}
                  </span>
                  <span>{t('workbench.dispatch.drawer.groupDeliveryHint')}</span>
                </div>
                {groups.awaitingDelivery.map(renderDispatchRow)}
                {extraInboxItems.map((cb) => (
                  <div
                    key={cb.job_id}
                    className="rs-row"
                    data-testid={`rs-inbox-row-${cb.job_id}`}
                  >
                    <div className="rs-row-top">
                      <div className="rs-row-id">
                        <span className="rs-row-name">
                          {cb.employee_id ? `@${cb.employee_id}` : cb.target_name || cb.job_id}
                        </span>
                      </div>
                      <span className="rs-row-sp" />
                      <span className="dp-stage st-receipt rs-stage-sm">
                        <i className="sdot" aria-hidden="true" />
                        <span>{t('workbench.dispatch.state.awaiting_callback_delivery')}</span>
                      </span>
                    </div>
                    {cb.task_summary ? <div className="rs-row-sum">{cb.task_summary}</div> : null}
                  </div>
                ))}
              </div>
            ) : null}
          </div>
        </div>
      ) : null}

      <button
        type="button"
        id="coaxial-dispatch-bar"
        data-testid="coaxial-dispatch-bar"
        data-state={holding ? 'holding' : 'running'}
        className={`rs-bar${holding ? ' is-holding' : ''}`}
        aria-expanded={expanded}
        onMouseDown={(e) => e.preventDefault()}
        onClick={() => setExpanded((v) => !v)}
      >
        <i className="rs-bar-dot" aria-hidden="true" />
        <span className="rs-bar-cnt">{activeCount}</span>
        <span className="rs-bar-msg">
          <span className="rs-bar-main">
            {holding
              ? holdingDetailParts.length > 0
                ? t('workbench.dispatch.bar.holdingWithDetails', {
                    n: activeCount,
                    details: holdingDetailParts.join(' · '),
                  })
                : t('workbench.dispatch.bar.holding', { n: activeCount })
              : t('workbench.dispatch.bar.running', { n: activeCount })}
          </span>
          {!holding && decisionCount > 0 ? (
            <span className="rs-mini-pill warn">
              {t('workbench.dispatch.pill.decision', { n: decisionCount })}
            </span>
          ) : null}
          {!holding && stalledCount > 0 ? (
            <span className="rs-mini-pill warn">
              {t('workbench.dispatch.pill.stalled', { n: stalledCount })}
            </span>
          ) : null}
          {!holding && pendingReceiptCount > 0 ? (
            <span className="rs-mini-pill receipt">
              {t('workbench.dispatch.pill.receipt', { n: pendingReceiptCount })}
            </span>
          ) : null}
        </span>
        <span className="rs-bar-hint">
          <span>
            {holding
              ? expanded
                ? t('workbench.dispatch.bar.collapse')
                : t('workbench.dispatch.bar.holdingExpand')
              : expanded
                ? t('workbench.dispatch.bar.collapseList')
                : t('workbench.dispatch.bar.expandList')}
          </span>
          {expanded ? (
            <ChevronDown size={12} aria-hidden="true" />
          ) : (
            <ChevronRight size={12} aria-hidden="true" />
          )}
        </span>
      </button>
    </div>
  );
}
