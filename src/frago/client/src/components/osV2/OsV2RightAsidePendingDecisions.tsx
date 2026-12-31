/**
 * OsV2RightAsidePendingDecisions — WebUI 2.0 L3 右侧顶部「待确认决策」公共区（PM-RELEASE-20261229-RIGHT-ASIDE-DECISIONS-S2）。
 *
 * 严格落实产品放行口径与已定稿唯一主原型规范：
 * - 纯粹只读导流队列：严禁在右侧内联作答或渲染选项按钮，点击条目直达对应会话并切回「对话 (Talk)」高亮目标未答卡片；
 * - 客户端零抖动轻本体投影（`projectRightAsidePendingDecisions`）：
 *   自动排除当前会话（`currentSessionId`）、过滤本地实时已答/运行态消退会话、按卡片真实发起时间 `card_created_at` 严格最老升序截取前 3 条；
 * - 排除当前会话后其余待确认数为 0（含全站 0 条或仅当前会话有卡）时返回 `null` 整块收起隐藏（零占位），「文件」与「其他任务」自然顶上；
 * - 区头柔和琥珀计数胶囊始终展示「排除当前会话后的其余待确认总数」；其余 > 3 条时底部展示单行递补尾注，<= 3 条时不显冗余尾注；
 * - 深浅双主题严格复用 `os-v2.css` 对称语义令牌，严禁 Tailwind 斜杠透明度拼接 CSS 变量。
 */

import { useMemo } from 'react';
import { useTranslation } from 'react-i18next';
import { MessageSquare } from 'lucide-react';
import type { DecisionInboxItem } from '@/types/api';
import type { EmployeePost } from '@/hooks/useEmployees';
import type { WorkbenchSession } from '@/hooks/useWorkbenchSessions';
import EmployeeAvatar from '@/components/employees/EmployeeAvatar';
import {
  isDecisionItemClearedByOverlay,
  projectRightAsidePendingDecisions,
  resolveDecisionCardCreatedAtMs,
  type SessionLedgerOverlaySlice,
} from '@/ontology/runtime';

const OLD_WAITING_THRESHOLD_MS = 6 * 3600 * 1000;

export interface OsV2RightAsidePendingDecisionsProps {
  items: readonly DecisionInboxItem[];
  currentSessionId: string | null;
  overlaysBySession: Readonly<Record<string, SessionLedgerOverlaySlice | undefined>>;
  rawSessionById?: ReadonlyMap<string, WorkbenchSession>;
  employeeById?: ReadonlyMap<string, EmployeePost>;
  nowMs?: number;
  onSelectDecision: (item: DecisionInboxItem) => void;
}

function formatDecisionWaitingAge(
  cardCreatedAtMs: number,
  nowMs: number,
  t: (key: string, opts?: Record<string, unknown>) => string
): string {
  if (!cardCreatedAtMs || cardCreatedAtMs <= 0) {
    return t('osV2.l3.pendingDecisionsAgeJustNow');
  }
  const diffSec = Math.max(0, Math.floor((nowMs - cardCreatedAtMs) / 1000));
  if (diffSec < 60) return t('osV2.l3.pendingDecisionsAgeJustNow');
  const diffMin = Math.floor(diffSec / 60);
  if (diffMin < 60) return t('osV2.l3.pendingDecisionsAgeMin', { n: diffMin });
  const diffHour = Math.floor(diffMin / 60);
  if (diffHour < 24) return t('osV2.l3.pendingDecisionsAgeHour', { n: diffHour });
  const diffDay = Math.floor(diffHour / 24);
  return t('osV2.l3.pendingDecisionsAgeDay', { n: diffDay });
}

export default function OsV2RightAsidePendingDecisions({
  items,
  currentSessionId,
  overlaysBySession,
  rawSessionById,
  employeeById,
  nowMs = Date.now(),
  onSelectDecision,
}: OsV2RightAsidePendingDecisionsProps) {
  const { t } = useTranslation();

  const projection = useMemo(
    () =>
      projectRightAsidePendingDecisions(items, {
        currentSessionId,
        isItemCleared: (item) => {
          const sid = (item.session_id ?? '').trim();
          if (!sid) return true;
          return isDecisionItemClearedByOverlay(
            item,
            overlaysBySession[sid],
            rawSessionById?.get(sid) ?? null,
            nowMs
          );
        },
      }),
    [items, currentSessionId, overlaysBySession, rawSessionById, nowMs]
  );

  // 空态硬口径：排除当前会话后其余待确认数为 0，整块收起隐藏（零高度占位），「文件」与「其他任务」自然顶上
  if (projection.totalOthers === 0) {
    return null;
  }

  const isOverflow = projection.overflowCount > 0;
  const orderText = isOverflow
    ? t('osV2.l3.pendingDecisionsOldestTop')
    : t('osV2.l3.pendingDecisionsOldestFirst');

  return (
    <section
      className="v2-tile-dense v2-aside-card v2-pdec-card"
      data-testid="v2-l3-pending-decisions-card"
      aria-label={t('osV2.l3.pendingDecisionsTitle')}
    >
      <div className="v2-aside-title v2-pdec-head">
        <span className="v2-pdec-hd-l">
          <span className="v2-dot amber v2-pdec-dot" aria-hidden="true" />
          <span>{t('osV2.l3.pendingDecisionsTitle')}</span>
        </span>
        <span className="v2-pdec-hd-r">
          <span className="v2-pdec-order" data-testid="v2-l3-pending-decisions-order">
            {orderText}
          </span>
          <span
            className="v2-pdec-cnt"
            data-testid="v2-l3-pending-decisions-count"
            title={t('osV2.l3.pendingDecisionsCountTip')}
          >
            {projection.totalOthers}
          </span>
        </span>
      </div>

      <div className="v2-pdec-list" data-testid="v2-l3-pending-decisions-list">
        {projection.visibleItems.map((item, idx) => {
          const sid = (item.session_id ?? '').trim();
          const empId = (item.employee_id ?? '').trim() || null;
          const emp = empId ? employeeById?.get(empId) ?? null : null;
          const ownerName =
            emp?.title?.trim() ||
            item.employee_name?.trim() ||
            t('osV2.l3.pendingDecisionsIndependentOwner');
          const resolvedAvatar = emp?.avatar_resolved ?? item.employee_avatar ?? null;
          const question =
            item.title?.trim() ||
            item.session_title?.trim() ||
            item.summary?.trim() ||
            t('osV2.l3.pendingDecisionsFallbackTitle');
          const sessionTitle = item.session_title?.trim() || question;
          const createdAtMs = resolveDecisionCardCreatedAtMs(item);
          const ageText = formatDecisionWaitingAge(createdAtMs, nowMs, t);
          const waitMs = createdAtMs > 0 ? Math.max(0, nowMs - createdAtMs) : 0;
          const isOld = idx === 0 || waitMs >= OLD_WAITING_THRESHOLD_MS;

          return (
            <button
              key={item.proposal_id || sid}
              type="button"
              className="v2-pdec-item"
              data-testid={`v2-l3-pending-decision-item-${idx}`}
              data-session-id={sid}
              data-card-record-id={item.card_record_id ?? ''}
              title={t('osV2.l3.pendingDecisionsItemTip', {
                who: ownerName,
                title: sessionTitle,
              })}
              onClick={() => onSelectDecision(item)}
            >
              <div className="v2-pdec-top">
                <span className="v2-pdec-who">
                  {empId ? (
                    <span className="v2-pdec-av">
                      <EmployeeAvatar
                        employeeId={empId}
                        avatar={resolvedAvatar}
                        size={18}
                        className="v2-pdec-av-comp"
                      />
                    </span>
                  ) : (
                    <span className="v2-pdec-av is-indep" aria-hidden="true">
                      <MessageSquare size={11} strokeWidth={2} />
                    </span>
                  )}
                  <span className="v2-pdec-emp">{ownerName}</span>
                </span>
                <span className="v2-pdec-meta">
                  <span className={`v2-pdec-age${isOld ? ' is-old' : ''}`}>{ageText}</span>
                  <span className="v2-pdec-go" aria-hidden="true">
                    →
                  </span>
                </span>
              </div>
              <div className="v2-pdec-q">{question}</div>
            </button>
          );
        })}
      </div>

      {isOverflow ? (
        <div className="v2-pdec-foot" data-testid="v2-l3-pending-decisions-overflow">
          <span>
            {t('osV2.l3.pendingDecisionsOverflow', { n: projection.overflowCount })}
          </span>
          <span className="v2-pdec-foot-hint">
            {t('osV2.l3.pendingDecisionsClickHint')}
          </span>
        </div>
      ) : null}
    </section>
  );
}
