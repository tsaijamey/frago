/**
 * OsV2EmployeeMultiTaskCanvas — 新版主从架构 L2 单员工看板（亦承接独立会话列表）。
 *
 * 严格落实 PM-RELEASE-20261228-OS2-MENU-CREW-L2-1 模块三与 03 号修订报告：
 * - 统一 1680px 断点嵌入双形态班底视野轨（宽屏 228px / 1440 紧凑态 64px，与 L3 1:1 零跳变）；
 * - 彻底废弃 50:50 平权两列与空列 `Running 0` 灰标；采用约 73% : 27% 非对称主从布局：
 *   1) 左宽主舞台 =「眼下与今天」：
 *      - 待拍板就地直接展开（OsV2InlineDecisionCard），多条并发采用「第 1 条全展开 + 第 2–N 条紧凑队列条点击切换」手风琴模式；
 *      - 运转中（含多槽位启动占位卡）：0 条时彻底隐藏，零空占位；
 *      - 异常与中断（条件独立区，不归入今日交付或历史，保持 >5 条折叠展开能力）；
 *      - 今日已交付：单一玻璃纸片容器 + 细分割线，未读青点优先 + 当天钟点倒序，附 1 行交付摘要，清零重复 Completed/你安排的/引擎名；
 *   2) 右窄副轨 =「历史清单（昨天与更早）」：
 *      - 低对比亚光无行级边框紧凑清单，按日期轻分组（昨天 / 近 3 天 / 更早），max-height 自适应长短历史零空黑盒；
 *      - 严格保留顶栏 `24h | 全部 N` 时间窗切换（实时联动右历史清单与局域筛选框 `筛选任务…`）；
 *      - 编辑岗位降为第一档纯图标 `🎚`，`+ 新建` 弹出 OS 2.0 精简 `NewSessionModal`（`compactInV2`）。
 */

import { useEffect, useMemo, useState, type ReactNode } from 'react';
import { createPortal } from 'react-dom';
import { useTranslation } from 'react-i18next';
import {
  ChevronDown,
  ChevronRight,
  ChevronUp,
  Loader2,
  MessageSquare,
  Plus,
  Search,
  SlidersHorizontal,
} from 'lucide-react';
import type { EmployeePost, EmployeeWorkSource } from '@/hooks/useEmployees';
import { useEmployeeSessions } from '@/hooks/useEmployeeSessions';
import { useStalledReconcile } from '@/hooks/useSessionIndexHealth';
import { useProjectedSessionList } from '@/hooks/useOptimisticSessionProjection';
import {
  canReconcileStalledSession,
  isSessionPlaceholderHandle,
} from '@/ontology/runtime';
import {
  TODAY_WINDOW_MS,
  activityTs,
  type WorkbenchSession,
} from '@/hooks/useWorkbenchSessions';
import type { PendingLaunch } from '@/hooks/useAgentClients';
import type { SessionLaunch } from '@/hooks/useSessionLaunch';
import type { EmployeeModalQueueItem } from '@/utils/employeeModalQueue';
import NewSessionModal, { type NewSessionDraft } from '@/components/sessionWorkbench/NewSessionModal';
import EmployeeAvatar from '@/components/employees/EmployeeAvatar';
import { formatStalledMetaText, shortAge } from '@/components/sessionWorkbench/SessionItem';
import { useUIStore } from '@/stores/uiStore';
import { OsV2LaunchPlaceholderCard } from './OsV2LaunchUI';
import OsV2InlineDecisionCard from './OsV2InlineDecisionCard';
import {
  L2_ABNORMAL_COLLAPSE_LIMIT,
  cleanV2SessionTitle,
  formatClockHm,
  formatMonthDay,
  getSessionDeliveryTs,
  isV2SessionAborted,
  isV2SessionRunning,
  partitionL2MasterDetail,
  type L2HistoryGroup,
  type TodayDeliveredItem,
} from './osV2Logic';

export interface OsV2EmployeeMultiTaskCanvasProps {
  /** 为 null 时表示独立会话视图（L2_INDEP）。 */
  employee: EmployeePost | null;
  /** 全局实时 workbenchSessions 中归属该员工（或独立会话）的快照。 */
  workbenchSessions: WorkbenchSession[];
  /** 归属本视图（当前员工或独立会话）的多槽位启动状态（由 OsV2Shell 托管）。 */
  launchSlots?: SessionLaunch[];
  /** 浏览器本地阅读水位线（用于派生今日已交付未读青点，严守零第二真源）。 */
  viewedAtBySessionId?: Readonly<Record<string, number>>;
  /** 外层 modalQueue 已缓存的待拍板解析条目，用于 0ms 就地展开。 */
  modalQueueItems?: readonly EmployeeModalQueueItem[];
  /** 嵌入 L2 左侧的双形态班底视野轨插槽。 */
  crewRail?: ReactNode;
  /** 班底视野轨当前是否为 64px 微轨紧凑态。 */
  crewRailCompact?: boolean;
  /** 用户在 <1680px 下是否手动强展了 228px 班底轨（用于自动微收右历史轨防溢出）。 */
  crewRailWideForced?: boolean;
  onSelectSession: (sessionId: string, session?: WorkbenchSession) => void;
  /** 由 OsV2Shell 托管的启动认领入口。 */
  onBeginLaunch?: (pending: PendingLaunch, text: string, draft?: NewSessionDraft) => void;
  /** 从 L2 启动占位卡主动进入已就绪会话。 */
  onOpenLaunchedSession?: (sessionId: string, launch: SessionLaunch) => void;
  /** 从 L2 失败占位卡触发原位「编辑重发」。 */
  onEditRetryLaunch?: (launch: SessionLaunch) => void;
  /** 从 L2 失败占位卡触发「放弃」移除该槽位。 */
  onDismissLaunch?: (handle: string) => void;
  /** 启动失败后「编辑重发」触发的重试草稿请求。 */
  retryRequest?: { draft: NewSessionDraft; seq: number } | null;
  onConsumeRetryRequest?: (seq: number) => void;
  onEditEmployee?: (emp: EmployeePost) => void;
  onChangeAvatar?: (emp: EmployeePost) => void;
  onSessionsChanged?: () => void;
  onDecisionSubmitted?: (sessionId: string) => void;
}

function sourceTagModifier(workSource: EmployeeWorkSource): string {
  switch (workSource) {
    case 'dispatch':
      return 'is-collab';
    case 'channel':
      return 'is-channel';
    case 'schedule':
      return 'is-schedule';
    case 'clone':
      return 'is-sub';
    default:
      return 'is-human';
  }
}

function sourceTagGlyph(workSource: EmployeeWorkSource): string | null {
  switch (workSource) {
    case 'dispatch':
      return '↳';
    case 'channel':
      return '◎';
    case 'schedule':
      return '◷';
    default:
      return null;
  }
}

export default function OsV2EmployeeMultiTaskCanvas({
  employee,
  workbenchSessions,
  launchSlots = [],
  viewedAtBySessionId,
  modalQueueItems = [],
  crewRail = null,
  crewRailCompact = false,
  crewRailWideForced = false,
  onSelectSession,
  onBeginLaunch,
  onOpenLaunchedSession,
  onEditRetryLaunch,
  onDismissLaunch,
  retryRequest,
  onConsumeRetryRequest,
  onEditEmployee,
  onChangeAvatar,
  onSessionsChanged,
  onDecisionSubmitted,
}: OsV2EmployeeMultiTaskCanvasProps) {
  const { t } = useTranslation();
  const showToast = useUIStore((s) => s.showToast);
  const empSessions = useEmployeeSessions(employee?.member_post_id ?? null, 'all', 20);
  const [timeWindow, setTimeWindow] = useState<'all' | '24h'>('all');
  const [searchQuery, setSearchQuery] = useState('');
  const [creating, setCreating] = useState(false);
  const [retryDraft, setRetryDraft] = useState<NewSessionDraft | null>(null);
  const [abnormalExpanded, setAbnormalExpanded] = useState(false);
  const [stalledExpanded, setStalledExpanded] = useState(false);
  const [expandedDecisionId, setExpandedDecisionId] = useState<string | null>(null);

  const stalledReconcile = useStalledReconcile(() => {
    empSessions.reload();
    onSessionsChanged?.();
  });

  // 切换员工或时间窗时重置折叠与展开游标
  useEffect(() => {
    setAbnormalExpanded(false);
    setStalledExpanded(false);
    setExpandedDecisionId(null);
  }, [employee?.member_post_id, timeWindow]);

  useEffect(() => {
    if (!retryRequest) return;
    setRetryDraft(retryRequest.draft);
    setCreating(true);
    onConsumeRetryRequest?.(retryRequest.seq);
  }, [retryRequest, onConsumeRetryRequest]);

  useEffect(() => {
    if (!creating) return;
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        setCreating(false);
        setRetryDraft(null);
      }
    };
    document.addEventListener('keydown', onKeyDown);
    return () => document.removeEventListener('keydown', onKeyDown);
  }, [creating]);

  // 合并员工分页会话与全局实时快照
  const rawMergedSessions = useMemo(() => {
    const map = new Map<string, WorkbenchSession>();
    if (employee) {
      for (const s of empSessions.sessions) {
        map.set(s.session_id, s);
      }
    }
    for (const s of workbenchSessions) {
      map.set(s.session_id, { ...(map.get(s.session_id) ?? s), ...s });
    }
    return [...map.values()];
  }, [employee, empSessions.sessions, workbenchSessions]);

  const projectedMergedSessions = useProjectedSessionList(rawMergedSessions);

  const visibleSessions = useMemo(() => {
    const cutoff = Date.now() - TODAY_WINDOW_MS;
    const q = searchQuery.trim().toLowerCase();
    return projectedMergedSessions.filter((s) => {
      if (isSessionPlaceholderHandle(s)) return false;
      if (timeWindow === '24h' && !isV2SessionRunning(s) && activityTs(s) < cutoff) {
        return false;
      }
      if (!q) return true;
      const title = cleanV2SessionTitle(s).toLowerCase();
      const digest = (s.digest_done || s.digest_stuck || '').toLowerCase();
      return title.includes(q) || digest.includes(q);
    });
  }, [projectedMergedSessions, timeWindow, searchQuery]);

  const masterDetail = useMemo(
    () =>
      partitionL2MasterDetail(visibleSessions, {
        activeLaunchCount: launchSlots.length,
        viewedAtBySessionId,
      }),
    [visibleSessions, launchSlots.length, viewedAtBySessionId]
  );

  // 多待拍板手风琴：当前展开项始终合法，确认一条后自动顶升下一条
  const activeExpandedDecisionId = useMemo(() => {
    if (masterDetail.decision.length === 0) return null;
    if (
      expandedDecisionId &&
      masterDetail.decision.some((s) => s.session_id === expandedDecisionId)
    ) {
      return expandedDecisionId;
    }
    return masterDetail.decision[0].session_id;
  }, [masterDetail.decision, expandedDecisionId]);

  const modalItemBySessionId = useMemo(() => {
    const map = new Map<string, EmployeeModalQueueItem>();
    for (const item of modalQueueItems) {
      map.set(item.sessionId, item);
    }
    return map;
  }, [modalQueueItems]);

  const visibleAbnormal = useMemo(() => {
    if (abnormalExpanded || masterDetail.abnormal.length <= L2_ABNORMAL_COLLAPSE_LIMIT) {
      return masterDetail.abnormal;
    }
    return masterDetail.abnormal.slice(0, L2_ABNORMAL_COLLAPSE_LIMIT);
  }, [masterDetail.abnormal, abnormalExpanded]);

  const hiddenAbnormalCount = Math.max(0, masterDetail.abnormal.length - visibleAbnormal.length);
  const unreadTodayCount = masterDetail.todayDelivered.filter((x) => x.unread).length;
  const totalSessionsCount = employee
    ? Math.max(empSessions.total, projectedMergedSessions.length)
    : projectedMergedSessions.length;
  const runningTotal = launchSlots.length + masterDetail.running.length;

  /** 非默认来源微标：隐藏默认基线 `human`（你安排的），只呈现跨岗/渠道/定时/分身。 */
  const renderNonDefaultSourceTag = (item: {
    work_source?: EmployeeWorkSource | null;
    work_source_label?: string | null;
    caller_employee_title?: string | null;
    caller_employee_id?: string | null;
    channel_label?: string | null;
    clone_label?: string | null;
  }) => {
    const src = item.work_source ?? 'human';
    if (src === 'human') return null;
    const callerLabel = item.caller_employee_title || item.caller_employee_id;
    const label =
      src === 'clone' && item.clone_label
        ? `${t('osV2.l1.sourceTag.clone')} · ${item.clone_label}`
        : (item.work_source_label || '').trim() ||
          (src === 'dispatch' && callerLabel
            ? t('osV2.l2.crossCallFrom', { caller: callerLabel })
            : src === 'channel' && item.channel_label
              ? item.channel_label
              : t(`osV2.l1.sourceTag.${src}`));
    if (!label) return null;
    const glyph = sourceTagGlyph(src);
    return (
      <span className={`v2-src-tag ${sourceTagModifier(src)}`}>
        {src === 'clone' ? (
          <span className="v2-sub-dot" aria-hidden="true" />
        ) : glyph ? (
          <span className="v2-src-glyph" aria-hidden="true">
            {glyph}
          </span>
        ) : null}
        <span>{label}</span>
      </span>
    );
  };

  /** 历史轻清单右侧极简来源短词（仅非默认来源才显示，如 协同 / 飞书 / 定时）。 */
  const resolveHistoryShortSource = (s: WorkbenchSession): string | null => {
    if (s.work_source === 'dispatch' || s.caller_employee_id || s.caller_employee_title) {
      return t('osV2.l2.historySrcCollab');
    }
    if (s.work_source === 'channel' || s.channel_label) {
      return (s.channel_label || '').replace(/群$/, '') || t('osV2.l2.historySrcChannel');
    }
    if (s.work_source === 'schedule' || s.schedule_id) {
      return t('osV2.l2.historySrcSchedule');
    }
    if (s.work_source === 'clone' || (s.clone_depth ?? 0) >= 1) {
      return t('osV2.l2.historySrcClone');
    }
    return null;
  };

  const handleDecisionLater = (sid: string) => {
    if (masterDetail.decision.length > 1) {
      const idx = masterDetail.decision.findIndex((s) => s.session_id === sid);
      const next = masterDetail.decision[(idx + 1) % masterDetail.decision.length];
      if (next) setExpandedDecisionId(next.session_id);
    } else {
      showToast(t('osV2.l2.decisionLaterDone'), 'info');
    }
  };

  const renderRunningRow = (s: WorkbenchSession) => {
    const title = cleanV2SessionTitle(s);
    const collabCount = s.running_collab_count ?? 0;
    const workerCount = s.running_worker_count ?? 0;

    return (
      <button
        key={s.session_id}
        type="button"
        className="v2-l2-run-card"
        data-testid={`v2-l2-task-${s.session_id}`}
        onClick={() => onSelectSession(s.session_id, s)}
      >
        <div className="v2-l2-run-l">
          <span className="v2-dot green" aria-hidden="true" />
          <div className="v2-l2-run-body">
            <div className="v2-l2-run-title" title={title}>
              {title}
            </div>
            <div className="v2-l2-run-tags">
              {renderNonDefaultSourceTag(s)}
              {collabCount > 0 ? (
                <span className="v2-src-tag is-sub">
                  <span className="v2-sub-dot" aria-hidden="true" />
                  <span>{t('osV2.l1.subCollab', { n: collabCount })}</span>
                </span>
              ) : null}
              {workerCount > 0 ? (
                <span className="v2-src-tag is-sub">
                  <span className="v2-sub-dot" aria-hidden="true" />
                  <span>{t('osV2.l1.subWorker', { n: workerCount })}</span>
                </span>
              ) : null}
            </div>
          </div>
        </div>
        <div className="v2-l2-run-r">
          <span className="v2-l2-run-age">{shortAge(activityTs(s))}</span>
          <ChevronRight size={14} strokeWidth={1.8} style={{ opacity: 0.6 }} />
        </div>
      </button>
    );
  };

  const renderAbnormalCard = (s: WorkbenchSession) => {
    const title = cleanV2SessionTitle(s);
    const aborted = isV2SessionAborted(s);
    const reasonText = aborted
      ? s.abort_reason && s.abort_reason !== 'process_terminated_mid_turn'
        ? s.abort_reason
        : t('osV2.l2.abortedDescDefault')
      : (s.digest_stuck || s.abort_reason || '').trim() || t('osV2.l2.errorDescDefault');

    return (
      <button
        key={s.session_id}
        type="button"
        className="v2-tile is-clickable v2-task-card is-aborted"
        data-testid={`v2-l2-aborted-task-${s.session_id}`}
        data-abnormal-kind={aborted ? 'aborted' : 'error'}
        onClick={() => onSelectSession(s.session_id, s)}
      >
        <div className="v2-l2-aborted-top">
          <div className="v2-task-title" title={title}>
            {title}
          </div>
          <span className="v2-l2-aborted-age">{shortAge(activityTs(s))}</span>
        </div>

        <div className="v2-task-meta-row">
          <span className="v2-badge danger">
            <span className="v2-dot danger" />
            {aborted ? t('osV2.abort.badgeAborted') : t('osV2.abort.badgeError')}
          </span>
          {renderNonDefaultSourceTag(s)}
        </div>

        <div className="v2-l2-abort-desc">{reasonText}</div>

        <div className="v2-task-foot">
          <span className="v2-l2-resume-link">
            <span>{aborted ? t('osV2.abort.resumeCta') : t('osV2.abort.retryCta')}</span>
            <ChevronRight size={13} strokeWidth={2} />
          </span>
        </div>
      </button>
    );
  };

  const renderTodayRow = (item: TodayDeliveredItem) => {
    const clockStr = formatClockHm(item.deliveryTs);
    return (
      <button
        key={item.session_id}
        type="button"
        className={`v2-l2-today-row${item.unread ? ' is-unread' : ' is-read'}`}
        data-testid={`v2-l2-today-task-${item.session_id}`}
        data-unread={item.unread ? 'true' : 'false'}
        onClick={() => onSelectSession(item.session_id, item.session ?? undefined)}
      >
        <span className="v2-l2-today-dot" aria-hidden="true" />
        <div className="v2-l2-today-main">
          <div className="v2-l2-today-r1">
            <span className="v2-l2-today-title" title={item.title}>
              {item.title}
            </span>
            {renderNonDefaultSourceTag(item)}
          </div>
          {item.summary ? (
            <div className="v2-l2-today-sum" title={item.summary}>
              {item.summary}
            </div>
          ) : null}
        </div>
        <div className="v2-l2-today-r">
          {clockStr ? <span className="v2-l2-today-time">{clockStr}</span> : null}
          <span className="v2-l2-today-chev" aria-hidden="true">
            ›
          </span>
        </div>
      </button>
    );
  };

  const formatHistoryGroupTitle = (grp: L2HistoryGroup): string => {
    if (grp.kind === 'yesterday') {
      return t('osV2.l2.historyGroupYesterday', { date: grp.dateLabel });
    }
    if (grp.kind === 'date') return grp.dateLabel;
    return t('osV2.l2.historyGroupEarlier');
  };

  const roleDesc = employee ? (employee.description || employee.work_scope || '').trim() : '';

  const boardContent = (
    <div className="v2-l2-board">
      {/* L2 抬头：头像 + 岗位名与职责 + 24h|全部 + 筛选任务… + 纯图标编辑岗位 + +新建 */}
      <div className="v2-l2-hd">
        <div className="v2-l2-identity">
          {employee ? (
            <EmployeeAvatar
              asButton={Boolean(onChangeAvatar)}
              employeeId={employee.member_post_id}
              avatar={employee.avatar_resolved}
              size={40}
              ariaLabel={employee.title}
              onClick={onChangeAvatar ? () => onChangeAvatar(employee) : undefined}
            />
          ) : (
            <div
              className="v2-tile"
              style={{
                width: 40,
                height: 40,
                borderRadius: 12,
                display: 'inline-flex',
                alignItems: 'center',
                justifyContent: 'center',
                flexShrink: 0,
              }}
            >
              <MessageSquare size={18} strokeWidth={1.6} />
            </div>
          )}

          <div style={{ minWidth: 0 }}>
            <h2 className="v2-l2-title">
              {employee ? employee.title : t('osV2.l2.independentTitle')}
            </h2>
            <div className="v2-l2-sub" title={roleDesc || t('osV2.l2.independentSub')}>
              {employee ? roleDesc || employee.member_post_id : t('osV2.l2.independentSub')}
            </div>
          </div>
        </div>

        <div className="v2-l2-actions">
          <div className="v2-segmented" role="tablist">
            <button
              type="button"
              role="tab"
              aria-selected={timeWindow === '24h'}
              className={`v2-seg-btn ${timeWindow === '24h' ? 'active' : ''}`}
              data-testid="v2-l2-win-24h"
              onClick={() => setTimeWindow('24h')}
            >
              {t('osV2.l2.win24h')}
            </button>
            <button
              type="button"
              role="tab"
              aria-selected={timeWindow === 'all'}
              className={`v2-seg-btn ${timeWindow === 'all' ? 'active' : ''}`}
              data-testid="v2-l2-win-all"
              onClick={() => setTimeWindow('all')}
            >
              {t('osV2.l2.winAll')} {totalSessionsCount}
            </button>
          </div>

          <div className="v2-inline-search v2-inline-search--l2">
            <Search size={13} strokeWidth={1.6} className="v2-inline-search-icon" />
            <input
              type="text"
              value={searchQuery}
              onChange={(e) => setSearchQuery(e.target.value)}
              placeholder={t('osV2.l2.searchPlaceholder')}
              data-testid="v2-l2-search"
            />
          </div>

          {/* 第一档纯图标：🎚 编辑岗位 */}
          {employee && onEditEmployee ? (
            <button
              type="button"
              className="v2-btn v2-btn-icon"
              data-testid="v2-l2-edit-employee-btn"
              title={t('osV2.l1.editPost')}
              aria-label={t('osV2.l1.editPost')}
              onClick={() => onEditEmployee(employee)}
            >
              <SlidersHorizontal size={15} strokeWidth={1.6} />
            </button>
          ) : null}

          <button
            type="button"
            className="v2-btn primary v2-btn--compact"
            data-testid="v2-l2-new-task-btn"
            onClick={() => {
              setRetryDraft(null);
              setCreating(true);
            }}
          >
            <Plus size={14} strokeWidth={1.8} />
            <span>{t('osV2.l2.newTask')}</span>
          </button>
        </div>
      </div>

      {employee &&
      empSessions.loading &&
      projectedMergedSessions.length === 0 &&
      launchSlots.length === 0 ? (
        <div
          className="v2-tile"
          style={{
            padding: 48,
            display: 'flex',
            alignItems: 'center',
            justifyContent: 'center',
            gap: 10,
          }}
        >
          <Loader2 size={16} className="cs-spin" />
          <span style={{ color: 'var(--text-muted)' }}>{t('common.loading')}</span>
        </div>
      ) : !masterDetail.hasAnyVisible && !searchQuery.trim() ? (
        <div
          className="v2-tile"
          style={{
            padding: 52,
            textAlign: 'center',
            display: 'flex',
            flexDirection: 'column',
            alignItems: 'center',
            gap: 12,
          }}
          data-testid="v2-l2-empty"
        >
          <div style={{ fontSize: 15, fontWeight: 600 }}>{t('osV2.l2.emptyTitle')}</div>
          <div style={{ fontSize: 13, color: 'var(--text-muted)' }}>{t('osV2.l2.emptyDesc')}</div>
          <button
            type="button"
            className="v2-btn primary"
            onClick={() => {
              setRetryDraft(null);
              setCreating(true);
            }}
          >
            <Plus size={14} strokeWidth={1.8} />
            <span>{t('osV2.l2.newTask')}</span>
          </button>
        </div>
      ) : (
        /* ==================== 73% : 27% 非对称主从双区 ==================== */
        <div className="v2-l2-split" data-testid="v2-l2-master-detail">
          {/* 左主舞台（约 73%）：眼下与今天 */}
          <div className="v2-l2-stage" data-testid="v2-l2-primary-stage">
            {/* 1. 待拍板就地展开区（多条手风琴并发） */}
            {masterDetail.decision.length > 0 ? (
              <section className="v2-l2-sec" data-testid="v2-l2-decision-section">
                <div className="v2-l2-sec-hd">
                  <div className="v2-l2-sec-l">
                    <span className="v2-dot amber" />
                    <span>{t('osV2.l2.colDecision')}</span>
                    <span className="v2-l2-sec-sub">{t('osV2.l2.decisionDirectHint')}</span>
                  </div>
                  <div className="v2-l2-sec-r">
                    <span>
                      {t('osV2.l2.decisionCountItem', { n: masterDetail.decision.length })}
                    </span>
                  </div>
                </div>

                {masterDetail.decision.map((decSession, idx) => {
                  const isExpanded = decSession.session_id === activeExpandedDecisionId;
                  const prefetched = modalItemBySessionId.get(decSession.session_id) ?? null;

                  if (isExpanded) {
                    return (
                      <OsV2InlineDecisionCard
                        key={decSession.session_id}
                        session={decSession}
                        prefetchedItem={prefetched}
                        position={
                          masterDetail.decision.length > 1
                            ? { current: idx + 1, total: masterDetail.decision.length }
                            : null
                        }
                        onOpenSession={onSelectSession}
                        onLater={handleDecisionLater}
                        onSubmitted={(sid) => {
                          onDecisionSubmitted?.(sid);
                          onSessionsChanged?.();
                        }}
                      />
                    );
                  }

                  // 第 2–N 条紧凑单行手风琴队列条
                  const qPreview =
                    prefetched?.decisionBlock?.question ||
                    (decSession.digest_stuck || '').trim();
                  return (
                    <button
                      key={decSession.session_id}
                      type="button"
                      className="v2-l2-dqueue-row"
                      data-testid={`v2-l2-decision-queue-row-${decSession.session_id}`}
                      onClick={() => setExpandedDecisionId(decSession.session_id)}
                    >
                      <span className="v2-l2-dqueue-l">
                        <span className="v2-l2-dqueue-idx">#{idx + 1}</span>
                        <span className="v2-l2-dqueue-t">{cleanV2SessionTitle(decSession)}</span>
                        {qPreview ? <span className="v2-l2-dqueue-q">{qPreview}</span> : null}
                      </span>
                      <span className="v2-l2-dqueue-r">
                        <span>{shortAge(activityTs(decSession))}</span>
                        <span>{t('osV2.l2.decisionExpandRow')}</span>
                      </span>
                    </button>
                  );
                })}
              </section>
            ) : null}

            {/* 2. 运转中（含多槽位启动占位卡；0 条彻底隐藏） */}
            {runningTotal > 0 ? (
              <section className="v2-l2-sec" data-testid="v2-l2-running-section">
                <div className="v2-l2-sec-hd">
                  <div className="v2-l2-sec-l">
                    <span className="v2-dot green" />
                    <span>{t('osV2.l2.colRunning')}</span>
                  </div>
                  <div className="v2-l2-sec-r" data-testid="v2-l2-running-count">
                    <span>{runningTotal}</span>
                  </div>
                </div>
                <div className="v2-task-stack">
                  {launchSlots.map((slot) => (
                    <OsV2LaunchPlaceholderCard
                      key={slot.handle}
                      launch={slot}
                      onOpenSession={(sid, item) => {
                        if (onOpenLaunchedSession) {
                          onOpenLaunchedSession(sid, item);
                        } else {
                          onSelectSession(sid);
                        }
                      }}
                      onEditRetry={(item) => {
                        if (onEditRetryLaunch) {
                          onEditRetryLaunch(item);
                        } else {
                          setRetryDraft(
                            item.draft ?? {
                              text: item.text,
                              images: [],
                              documents: [],
                              cwd: item.cwd,
                            }
                          );
                          onDismissLaunch?.(item.handle);
                          setCreating(true);
                        }
                      }}
                      onDismiss={(handle) => onDismissLaunch?.(handle)}
                    />
                  ))}
                  {masterDetail.running.map(renderRunningRow)}
                </div>
              </section>
            ) : null}

            {/* 2.5 异常与中断（条件独立区，绝不混入今日已交付或历史） */}
            {masterDetail.abnormal.length > 0 ? (
              <section className="v2-l2-sec" data-testid="v2-l2-aborted-section">
                <div className="v2-col-head is-danger" style={{ marginBottom: 4 }}>
                  <span className="v2-col-title is-danger">
                    <span className="v2-dot danger" />
                    <span>{t('osV2.l2.colAbnormal')}</span>
                    <span className="v2-col-note">· {t('osV2.l2.colAbnormalNote')}</span>
                  </span>
                  <span className="v2-col-count is-danger" data-testid="v2-l2-abnormal-count">
                    {masterDetail.abnormal.length}
                  </span>
                </div>
                <div className="v2-task-stack">{visibleAbnormal.map(renderAbnormalCard)}</div>
                {masterDetail.abnormal.length > L2_ABNORMAL_COLLAPSE_LIMIT ? (
                  <button
                    type="button"
                    className="v2-abnormal-toggle-btn"
                    data-testid="v2-l2-abnormal-toggle"
                    onClick={() => setAbnormalExpanded((v) => !v)}
                  >
                    {abnormalExpanded ? (
                      <>
                        <ChevronUp size={13} strokeWidth={2} />
                        <span>{t('osV2.l2.collapseAbnormal')}</span>
                      </>
                    ) : (
                      <>
                        <ChevronDown size={13} strokeWidth={2} />
                        <span>{t('osV2.l2.expandAbnormal', { n: hiddenAbnormalCount })}</span>
                      </>
                    )}
                  </button>
                ) : null}
              </section>
            ) : null}

            {/* 2.6 Top-1 待核实停滞（异常与中断下方独立柔和琥珀灰默认折收条；0 条彻底隐藏） */}
            {masterDetail.stalled.length > 0 ? (() => {
              const reconcilableIds = masterDetail.stalled
                .filter((s) => canReconcileStalledSession(s))
                .map((s) => s.session_id);
              return (
                <section className="v2-l2-sec v2-l2-stalled-sec" data-testid="v2-l2-stalled-section">
                  <div className="v2-l2-stalled-bar">
                    <button
                      type="button"
                      className="v2-l2-stalled-toggle"
                      data-testid="v2-l2-stalled-toggle"
                      aria-expanded={stalledExpanded}
                      title={t('workbench.stalled.sectionHint')}
                      onClick={() => setStalledExpanded((v) => !v)}
                    >
                      {stalledExpanded ? (
                        <ChevronDown size={13} strokeWidth={1.9} aria-hidden="true" />
                      ) : (
                        <ChevronRight size={13} strokeWidth={1.9} aria-hidden="true" />
                      )}
                      <span className="v2-l2-stalled-dot" aria-hidden="true" />
                      <span className="v2-l2-stalled-title">
                        {t('workbench.stalled.sectionTitle')}
                      </span>
                      <span className="v2-l2-stalled-cnt" data-testid="v2-l2-stalled-count">
                        {masterDetail.stalled.length}
                      </span>
                    </button>
                    {reconcilableIds.length > 0 ? (
                      <button
                        type="button"
                        className="v2-l2-stalled-archive-btn"
                        data-testid="v2-l2-stalled-archive-all"
                        disabled={stalledReconcile.reconcilingBatch}
                        onClick={() => void stalledReconcile.reconcileAll(reconcilableIds)}
                      >
                        {stalledReconcile.reconcilingBatch
                          ? t('workbench.stalled.archiving')
                          : t('workbench.stalled.archiveAll')}
                      </button>
                    ) : null}
                  </div>
                  {stalledExpanded ? (
                    <div className="v2-l2-stalled-list" data-testid="v2-l2-stalled-list">
                      {masterDetail.stalled.map((s) => {
                        const title = cleanV2SessionTitle(s);
                        const meta = formatStalledMetaText(s, t);
                        const rowBusy =
                          stalledReconcile.reconcilingBatch ||
                          stalledReconcile.reconcilingIds.has(s.session_id);
                        return (
                          <div
                            key={s.session_id}
                            className="v2-l2-stalled-row"
                            data-testid={`v2-l2-stalled-row-${s.session_id}`}
                          >
                            <button
                              type="button"
                              className="v2-l2-stalled-row-main"
                              onClick={() => onSelectSession(s.session_id, s)}
                            >
                              <span className="v2-l2-stalled-row-t" title={title}>
                                {title}
                              </span>
                              <span className="v2-l2-stalled-row-meta">{meta}</span>
                            </button>
                            {canReconcileStalledSession(s) ? (
                              <button
                                type="button"
                                className="v2-l2-stalled-end-btn"
                                data-testid={`v2-l2-stalled-end-${s.session_id}`}
                                disabled={rowBusy}
                                onClick={() => void stalledReconcile.reconcileOne(s.session_id)}
                              >
                                {rowBusy
                                  ? t('workbench.stalled.archiving')
                                  : t('workbench.stalled.markEnded')}
                              </button>
                            ) : null}
                          </div>
                        );
                      })}
                    </div>
                  ) : null}
                </section>
              );
            })() : null}

            {/* 3. 今日已交付（单一玻璃纸片容器，未读青点优先 + 钟点倒序） */}
            {masterDetail.todayDelivered.length > 0 ? (
              <section className="v2-l2-sec" data-testid="v2-l2-today-section">
                <div className="v2-l2-sec-hd">
                  <div className="v2-l2-sec-l">
                    <span className="v2-dot receipt" />
                    <span>{t('osV2.l2.todayTitle')}</span>
                    <span className="v2-l2-sec-sub">{t('osV2.l2.todayOrderHint')}</span>
                  </div>
                  <div className="v2-l2-sec-r">
                    {unreadTodayCount > 0 ? (
                      <>
                        <span className="v2-l2-unread-pill" data-testid="v2-l2-today-unread">
                          {t('osV2.l2.todayUnreadCount', { n: unreadTodayCount })}
                        </span>
                        <span>·</span>
                      </>
                    ) : null}
                    <span data-testid="v2-l2-today-count">
                      {masterDetail.todayDelivered.length}
                    </span>
                  </div>
                </div>

                <div className="v2-l2-today-sheet">
                  {masterDetail.todayDelivered.map(renderTodayRow)}
                </div>
              </section>
            ) : masterDetail.decision.length === 0 &&
              runningTotal === 0 &&
              masterDetail.abnormal.length === 0 &&
              masterDetail.stalled.length === 0 ? (
              <div className="v2-l2-today-empty" data-testid="v2-l2-today-empty">
                <div className="v2-l2-today-empty-t">{t('osV2.l2.todayEmptyTitle')}</div>
                <div className="v2-l2-today-empty-d">{t('osV2.l2.todayEmptyDesc')}</div>
              </div>
            ) : null}
          </div>

          {/* 右窄轨（约 27%）：低对比亚光历史轻清单（昨天与更早） */}
          <aside className="v2-l2-history" data-testid="v2-l2-history-rail">
            <div className="v2-l2-hist-hd">
              <div className="v2-l2-hist-hd-l">
                <span>{t('osV2.l2.historyTitle')}</span>
                <span className="v2-l2-hist-cnt" data-testid="v2-l2-history-count">
                  {Math.max(
                    masterDetail.history.length,
                    timeWindow === 'all' && !searchQuery.trim()
                      ? Math.max(
                          0,
                          totalSessionsCount -
                            masterDetail.decision.length -
                            masterDetail.running.length -
                            masterDetail.abnormal.length -
                            masterDetail.stalled.length -
                            masterDetail.todayDelivered.length
                        )
                      : masterDetail.history.length
                  )}
                </span>
              </div>
              <span className="v2-l2-hist-hd-r">
                {timeWindow === '24h' ? t('osV2.l2.historySub24h') : t('osV2.l2.historySub')}
              </span>
            </div>

            <div className="v2-l2-hist-scroll">
              {masterDetail.historyGroups.length === 0 ? (
                <div className="v2-l2-hist-empty">{t('osV2.l2.historyEmpty')}</div>
              ) : (
                masterDetail.historyGroups.map((grp) => (
                  <div key={grp.key} data-testid={`v2-l2-hist-grp-${grp.key}`}>
                    <div className="v2-l2-hist-grp">{formatHistoryGroupTitle(grp)}</div>
                    {grp.sessions.map((s) => {
                      const title = cleanV2SessionTitle(s);
                      const srcShort = resolveHistoryShortSource(s);
                      const ts = getSessionDeliveryTs(s);
                      const timeText =
                        grp.kind === 'yesterday' ? formatClockHm(ts) : formatMonthDay(ts);
                      return (
                        <button
                          key={s.session_id}
                          type="button"
                          className="v2-l2-hist-row"
                          data-testid={`v2-l2-task-${s.session_id}`}
                          onClick={() => onSelectSession(s.session_id, s)}
                        >
                          <span className="v2-l2-hist-t" title={title}>
                            {title}
                          </span>
                          <span className="v2-l2-hist-meta">
                            {srcShort ? <span className="v2-l2-hist-src">{srcShort}</span> : null}
                            <span>{timeText}</span>
                          </span>
                        </button>
                      );
                    })}
                  </div>
                ))
              )}
            </div>

            <div className="v2-l2-hist-ft">
              <span>
                {t('osV2.l2.historyFooterCount', {
                  shown: masterDetail.history.length,
                  total: Math.max(
                    masterDetail.history.length,
                    timeWindow === 'all' && !searchQuery.trim()
                      ? Math.max(
                          0,
                          totalSessionsCount -
                            masterDetail.decision.length -
                            masterDetail.running.length -
                            masterDetail.abnormal.length -
                            masterDetail.stalled.length -
                            masterDetail.todayDelivered.length
                        )
                      : masterDetail.history.length
                  ),
                })}
              </span>
              {employee && empSessions.hasMore ? (
                <button
                  type="button"
                  className="v2-l2-hist-more-btn"
                  data-testid="v2-l2-load-more-btn"
                  disabled={empSessions.loadingMore}
                  onClick={() => void empSessions.loadMore()}
                >
                  {empSessions.loadingMore
                    ? t('osV2.l2.loadingMore')
                    : t('osV2.l2.loadMore')}
                </button>
              ) : (
                <span>{t('osV2.l2.historyFooterFilter')}</span>
              )}
            </div>
          </aside>
        </div>
      )}
    </div>
  );

  return (
    <div
      className={crewRail ? 'v2-container--l2-wide' : 'v2-container'}
      data-testid={employee ? 'v2-l2-employee-canvas' : 'v2-l2-independent-canvas'}
      data-layout-mode={masterDetail.hasAnyVisible ? 'master-detail' : 'empty'}
    >
      {crewRail ? (
        <div
          className={`v2-l2-rail-grid${crewRailCompact ? ' is-rail-compact' : ''}${
            crewRailWideForced ? ' is-wide-forced' : ''
          }`}
        >
          <div className="v2-l2-rail-sticky">{crewRail}</div>
          {boardContent}
        </div>
      ) : (
        boardContent
      )}

      {/* P0-3: 通过 Portal + fixed inset-0 z-[1100] 居中圆角磨砂弹窗承载精简版 NewSessionModal */}
      {creating
        ? createPortal(
            <div
              className="v2-modal-backdrop fixed inset-0 z-[1100] flex items-center justify-center p-4"
              data-testid="v2-new-task-portal"
              role="dialog"
              aria-modal="true"
              onMouseDown={(e) => {
                if (e.target === e.currentTarget) {
                  setCreating(false);
                  setRetryDraft(null);
                }
              }}
            >
              <div className="v2-modal-dialog" data-testid="v2-new-task-dialog">
                <NewSessionModal
                  isOpen={creating}
                  lockedEmployee={employee ?? undefined}
                  initialDraft={retryDraft}
                  compactInV2
                  onOpenEmployeeDetail={onEditEmployee}
                  onClose={() => {
                    setCreating(false);
                    setRetryDraft(null);
                  }}
                  onCreated={(pending, text, draft) => {
                    setCreating(false);
                    setRetryDraft(null);
                    onBeginLaunch?.(pending, text, draft);
                    onSessionsChanged?.();
                  }}
                />
              </div>
            </div>,
            document.body
          )
        : null}
    </div>
  );
}
