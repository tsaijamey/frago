/**
 * OsV2EmployeeMultiTaskCanvas — L2 单员工多任务自适应平铺画布（亦承接独立会话列表）。
 *
 * 严格落实：
 * - P1-3: 复用 `useEmployeeSessions(memberPostId, 'all', 20)` + 合并实时 `workbenchSessions`；
 *   空列自适应收敛（3 列均分 / 2 列 50:50 + 空列灰标 / 仅 1 列展开为 3 列网格 + 分页加载更多 / 0 会话空态）；
 * - PM-RELEASE-20261221-OS2-LAUNCH-AND-ABORT-FE-1:
 *   1) 移除冗余 `fallbackLaunch`，统一由 `OsV2Shell` 注入按 `handle` 索引的多槽位 `launchSlots`；
 *   2) 左栏「运转中」列顶部渲染多槽位启动占位卡（进行中 3 步进度条 + 活体保活提示 + 失败原位「放弃/编辑重发」）；
 *   3) 复用 1.0 统一生命周期判定，左栏下方单设「异常与中断 · 不归入已完成」分组（有异常才渲染，随 24h/全部过滤，超 5 条默认折叠展开其余），右侧「已完成」零混入。
 */

import { useEffect, useMemo, useState } from 'react';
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
import type { EmployeePost } from '@/hooks/useEmployees';
import { useEmployeeSessions } from '@/hooks/useEmployeeSessions';
import { useProjectedSessionList } from '@/hooks/useOptimisticSessionProjection';
import {
  TODAY_WINDOW_MS,
  activityTs,
  type WorkbenchSession,
} from '@/hooks/useWorkbenchSessions';
import type { PendingLaunch } from '@/hooks/useAgentClients';
import type { SessionLaunch } from '@/hooks/useSessionLaunch';
import NewSessionModal, { type NewSessionDraft } from '@/components/sessionWorkbench/NewSessionModal';
import EmployeeAvatar from '@/components/employees/EmployeeAvatar';
import { shortAge } from '@/components/sessionWorkbench/SessionItem';
import { OsV2LaunchPlaceholderCard } from './OsV2LaunchUI';
import {
  L2_ABNORMAL_COLLAPSE_LIMIT,
  cleanV2SessionTitle,
  isV2SessionAborted,
  isV2SessionRunning,
  partitionL2Columns,
  type L2ColumnKey,
} from './osV2Logic';

export interface OsV2EmployeeMultiTaskCanvasProps {
  /** 为 null 时表示独立会话视图（L2_INDEP）。 */
  employee: EmployeePost | null;
  /** 全局实时 workbenchSessions 中归属该员工（或独立会话）的快照。 */
  workbenchSessions: WorkbenchSession[];
  /** 归属本视图（当前员工或独立会话）的多槽位启动状态（由 OsV2Shell 托管）。 */
  launchSlots?: SessionLaunch[];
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
}

export default function OsV2EmployeeMultiTaskCanvas({
  employee,
  workbenchSessions,
  launchSlots = [],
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
}: OsV2EmployeeMultiTaskCanvasProps) {
  const { t } = useTranslation();
  const empSessions = useEmployeeSessions(employee?.member_post_id ?? null, 'all', 20);
  const [timeWindow, setTimeWindow] = useState<'all' | '24h'>('all');
  const [searchQuery, setSearchQuery] = useState('');
  const [creating, setCreating] = useState(false);
  const [retryDraft, setRetryDraft] = useState<NewSessionDraft | null>(null);
  const [abnormalExpanded, setAbnormalExpanded] = useState(false);

  // 切换员工或时间窗时恢复默认折叠态（超 5 条折叠）
  useEffect(() => {
    setAbnormalExpanded(false);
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

  // 合并员工分页会话与全局实时快照（保证刚发起的新任务与轻本体乐观态立刻可见）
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

  const mergedSessions = useMemo(
    () =>
      [...projectedMergedSessions].sort((a, b) => {
        const aRun = isV2SessionRunning(a) ? 1 : 0;
        const bRun = isV2SessionRunning(b) ? 1 : 0;
        if (aRun !== bRun) return bRun - aRun;
        return activityTs(b) - activityTs(a);
      }),
    [projectedMergedSessions]
  );

  const visibleSessions = useMemo(() => {
    const cutoff = Date.now() - TODAY_WINDOW_MS;
    const q = searchQuery.trim().toLowerCase();
    return mergedSessions.filter((s) => {
      if (timeWindow === '24h' && !isV2SessionRunning(s) && activityTs(s) < cutoff) {
        return false;
      }
      if (!q) return true;
      return cleanV2SessionTitle(s).toLowerCase().includes(q);
    });
  }, [mergedSessions, timeWindow, searchQuery]);

  const partition = useMemo(
    () => partitionL2Columns(visibleSessions, { activeLaunchCount: launchSlots.length }),
    [visibleSessions, launchSlots.length]
  );

  const visibleAbnormal = useMemo(() => {
    if (abnormalExpanded || partition.abnormal.length <= L2_ABNORMAL_COLLAPSE_LIMIT) {
      return partition.abnormal;
    }
    return partition.abnormal.slice(0, L2_ABNORMAL_COLLAPSE_LIMIT);
  }, [partition.abnormal, abnormalExpanded]);

  const hiddenAbnormalCount = Math.max(0, partition.abnormal.length - visibleAbnormal.length);

  const colLabel = (key: L2ColumnKey): string => {
    if (key === 'decision') return t('osV2.l2.colDecision');
    if (key === 'running') return t('osV2.l2.colRunning');
    return t('osV2.l2.colCompleted');
  };

  const colDotClass = (key: L2ColumnKey): string => {
    if (key === 'decision') return 'amber';
    if (key === 'running') return 'green';
    return 'muted';
  };

  const renderSourceTags = (s: WorkbenchSession) => {
    const callerLabel = s.caller_employee_title || s.caller_employee_id;
    const workSource = s.work_source ?? null;
    const sourceLabel =
      (s.work_source_label || '').trim() ||
      (callerLabel ? t('osV2.l2.crossCallFrom', { caller: callerLabel }) : '');
    const sourceMod =
      workSource === 'dispatch'
        ? 'is-collab'
        : workSource === 'channel'
          ? 'is-channel'
          : workSource === 'schedule'
            ? 'is-schedule'
            : workSource === 'clone'
              ? 'is-sub'
              : callerLabel
                ? 'is-collab'
                : 'is-human';
    const sourceGlyph =
      workSource === 'dispatch' || (!workSource && callerLabel)
        ? '↳'
        : workSource === 'channel'
          ? '◎'
          : workSource === 'schedule'
            ? '◷'
            : null;
    const collabCount = s.running_collab_count ?? 0;
    const workerCount = s.running_worker_count ?? 0;

    return (
      <>
        {sourceLabel ? (
          <span className={`v2-src-tag ${sourceMod}`}>
            {workSource === 'clone' ? (
              <span className="v2-sub-dot" aria-hidden="true" />
            ) : sourceGlyph ? (
              <span className="v2-src-glyph" aria-hidden="true">
                {sourceGlyph}
              </span>
            ) : null}
            <span>{sourceLabel}</span>
          </span>
        ) : null}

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
      </>
    );
  };

  const renderTaskCard = (s: WorkbenchSession, colKey: L2ColumnKey) => {
    const title = cleanV2SessionTitle(s);

    return (
      <button
        key={s.session_id}
        type="button"
        className={`v2-tile is-clickable v2-task-card ${
          colKey === 'decision' ? 'is-decision' : colKey === 'running' ? 'is-running' : ''
        }`}
        data-testid={`v2-l2-task-${s.session_id}`}
        onClick={() => onSelectSession(s.session_id, s)}
      >
        <div className="v2-task-title" title={title}>
          {title}
        </div>

        <div className="v2-task-meta-row">
          {colKey === 'decision' ? (
            <span className="v2-badge amber">
              <span className="v2-dot amber" />
              {t('osV2.l2.colDecision')}
            </span>
          ) : colKey === 'running' ? (
            <span className="v2-badge green">
              <span className="v2-dot green" />
              {t('osV2.l2.colRunning')}
            </span>
          ) : (
            <span className="v2-badge">{t('osV2.l2.colCompleted')}</span>
          )}
          {renderSourceTags(s)}
        </div>

        <div className="v2-task-foot">
          <span className="mono" style={{ opacity: 0.72 }}>
            {s.family || 'session'}
          </span>
          <span>{shortAge(activityTs(s))}</span>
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
          {renderSourceTags(s)}
        </div>

        <div className="v2-l2-abort-desc">{reasonText}</div>

        <div className="v2-task-foot">
          <span className="mono" style={{ opacity: 0.78 }}>
            {s.family || 'session'}
          </span>
          <span className="v2-l2-resume-link">
            <span>{aborted ? t('osV2.abort.resumeCta') : t('osV2.abort.retryCta')}</span>
            <ChevronRight size={13} strokeWidth={2} />
          </span>
        </div>
      </button>
    );
  };

  const renderRunningColumnContent = () => {
    const runningTotal = launchSlots.length + partition.running.length;
    return (
      <>
        {runningTotal > 0 ? (
          <>
            <div className="v2-col-head">
              <span className="v2-col-title">
                <span className="v2-dot green" />
                <span>{t('osV2.l2.colRunning')}</span>
              </span>
              <span className="v2-col-count" data-testid="v2-l2-running-count">
                {runningTotal}
              </span>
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
              {partition.running.map((s) => renderTaskCard(s, 'running'))}
            </div>
          </>
        ) : null}

        {partition.abnormal.length > 0 ? (
          <div
            className={runningTotal > 0 ? 'v2-col-sec-gap' : ''}
            data-testid="v2-l2-aborted-section"
          >
            <div className="v2-col-head is-danger">
              <span className="v2-col-title is-danger">
                <span className="v2-dot danger" />
                <span>{t('osV2.l2.colAbnormal')}</span>
                <span className="v2-col-note">· {t('osV2.l2.colAbnormalNote')}</span>
              </span>
              <span className="v2-col-count is-danger" data-testid="v2-l2-abnormal-count">
                {partition.abnormal.length}
              </span>
            </div>
            <div className="v2-task-stack">
              {visibleAbnormal.map((s) => renderAbnormalCard(s))}
            </div>
            {partition.abnormal.length > L2_ABNORMAL_COLLAPSE_LIMIT ? (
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
          </div>
        ) : null}
      </>
    );
  };

  const roleDesc = employee ? (employee.description || employee.work_scope || '').trim() : '';

  return (
    <div
      className="v2-container"
      data-testid={employee ? 'v2-l2-employee-canvas' : 'v2-l2-independent-canvas'}
      data-layout-mode={partition.layoutMode}
    >
      {/* L2 画布抬头 + 画布级新建任务 */}
      <div className="v2-l2-header">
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
              {t('osV2.l2.winAll')} ({employee ? Math.max(empSessions.total, mergedSessions.length) : mergedSessions.length})
            </button>
          </div>

          <div className="v2-inline-search">
            <Search size={13} strokeWidth={1.6} className="v2-inline-search-icon" />
            <input
              type="text"
              value={searchQuery}
              onChange={(e) => setSearchQuery(e.target.value)}
              placeholder={t('osV2.searchPlaceholder')}
              data-testid="v2-l2-search"
            />
          </div>

          {employee && onEditEmployee ? (
            <button
              type="button"
              className="v2-btn"
              data-testid="v2-l2-edit-employee-btn"
              onClick={() => onEditEmployee(employee)}
            >
              <SlidersHorizontal size={14} strokeWidth={1.6} />
              <span>{t('osV2.l1.editPost')}</span>
            </button>
          ) : null}

          <button
            type="button"
            className="v2-btn primary"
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

      {/* 空列顶部灰标收敛条 */}
      {partition.layoutMode !== 'empty' && partition.emptyColumns.length > 0 ? (
        <div className="v2-collapsed-strip" data-testid="v2-l2-collapsed-strip">
          {partition.emptyColumns.map((colKey) => (
            <span
              key={colKey}
              className="v2-collapsed-chip"
              data-testid={`v2-l2-empty-chip-${colKey}`}
            >
              <span className={`v2-dot ${colDotClass(colKey)}`} />
              <span>{t('osV2.l2.emptyColZero', { label: colLabel(colKey) })}</span>
            </span>
          ))}
        </div>
      ) : null}

      {employee && empSessions.loading && mergedSessions.length === 0 && launchSlots.length === 0 ? (
        <div
          className="v2-tile"
          style={{ padding: 48, display: 'flex', alignItems: 'center', justifyContent: 'center', gap: 10 }}
        >
          <Loader2 size={16} className="cs-spin" />
          <span style={{ color: 'var(--text-muted)' }}>{t('common.loading')}</span>
        </div>
      ) : partition.layoutMode === 'empty' ? (
        <div
          className="v2-tile"
          style={{ padding: 52, textAlign: 'center', display: 'flex', flexDirection: 'column', alignItems: 'center', gap: 12 }}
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
      ) : partition.layoutMode === 'grid-expanded' ? (
        <div data-testid="v2-l2-grid-expanded">
          <div className="v2-col-head">
            <span className="v2-col-title">
              <span className={`v2-dot ${colDotClass(partition.nonEmptyColumns[0].key)}`} />
              <span>{colLabel(partition.nonEmptyColumns[0].key)}</span>
            </span>
            <span className="v2-col-count">{partition.nonEmptyColumns[0].sessions.length}</span>
          </div>
          <div className="v2-task-grid-expanded">
            {partition.nonEmptyColumns[0].sessions.map((s) =>
              renderTaskCard(s, partition.nonEmptyColumns[0].key)
            )}
          </div>
        </div>
      ) : (
        <div
          className={`v2-l2-columns ${partition.layoutMode}`}
          data-testid={`v2-l2-${partition.layoutMode}`}
        >
          {partition.nonEmptyColumns.map((col) => (
            <div key={col.key} data-testid={`v2-l2-col-${col.key}`}>
              {col.key === 'running' ? (
                renderRunningColumnContent()
              ) : (
                <>
                  <div className="v2-col-head">
                    <span className="v2-col-title">
                      <span className={`v2-dot ${colDotClass(col.key)}`} />
                      <span>{colLabel(col.key)}</span>
                    </span>
                    <span className="v2-col-count">{col.sessions.length}</span>
                  </div>
                  <div className="v2-task-stack">
                    {col.sessions.map((s) => renderTaskCard(s, col.key))}
                  </div>
                </>
              )}
            </div>
          ))}
        </div>
      )}

      {/* 员工会话分页加载更多 */}
      {employee && empSessions.hasMore ? (
        <div className="v2-load-more-wrap">
          <button
            type="button"
            className="v2-btn"
            data-testid="v2-l2-load-more-btn"
            disabled={empSessions.loadingMore}
            onClick={() => void empSessions.loadMore()}
          >
            {empSessions.loadingMore ? (
              <>
                <Loader2 size={14} className="cs-spin" />
                <span>{t('osV2.l2.loadingMore')}</span>
              </>
            ) : (
              <span>{t('osV2.l2.loadMore')}</span>
            )}
          </button>
        </div>
      ) : null}

      {/* P0-3: 通过 Portal + fixed inset-0 z-[1100] 居中圆角磨砂弹窗承载真实 NewSessionModal */}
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
