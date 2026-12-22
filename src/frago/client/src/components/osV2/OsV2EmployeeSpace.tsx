/**
 * OsV2EmployeeSpace — Employee L1 员工平铺画布（方案 A ·「动态工位条」）。
 *
 * 严格落实放行单 PM-RELEASE-20261220-OS2-EMP-CARDS-A1 核心设计原则「静时如名片，动时如工位牌」：
 * - 真运转置顶分区：待拍板与运转中员工聚合在顶部「正在运转」区，待命与零会话员工静默归入下方「待命与近期活跃」区，彻底消灭假绿标；
 * - 方案 A 动态工位条：运转中/待拍板卡片中部切换为紧贴包裹的内嵌「实时工位槽」，最多展示 2 条任务（超出以 +N 项收口）；
 * - 全来源普通人语言微标：你安排的 / 来自 <调用方> / 外部渠道名 / 定时巡检 / 分身，叠加 +N 协同中 / +N 后台在跑 呼吸微标；
 * - 两级点击直达：点击具体任务行直达该会话（L3），点击卡片其余区域进入该员工多任务画布（L2），严格隔离事件冒泡；
 * - 单行来源筛选胶囊与五档互斥状态筛选联动，保证顶栏脉搏、筛选条、分区抬头、卡片徽标 100% 口径对齐。
 */

import { useEffect, useMemo, useState } from 'react';
import { useTranslation } from 'react-i18next';
import {
  Briefcase,
  Image,
  Loader2,
  MessageSquare,
  MoreHorizontal,
  Plus,
  RefreshCw,
  Search,
  SlidersHorizontal,
} from 'lucide-react';
import {
  syncEmployeeLedger,
  type EmployeeActiveTask,
  type EmployeePost,
  type EmployeeWorkSource,
} from '@/hooks/useEmployees';
import type { WorkbenchSession } from '@/hooks/useWorkbenchSessions';
import { useUIStore } from '@/stores/uiStore';
import EmployeeAvatar from '@/components/employees/EmployeeAvatar';
import { shortAge } from '@/components/sessionWorkbench/SessionItem';
import {
  classifyEmployeeBucket,
  cleanV2TextTitle,
  computeL1BucketCounts,
  getEmployeeActiveSessions,
  getEmployeeActiveSourceCounts,
  getEmployeeActiveTasks,
  getEmployeeLatestActivityMs,
  getEmployeePendingDecisionCount,
  getEmployeeRunningWorkerCount,
  getEmployeeTotalSessions,
  matchesEmployeeSourceFilter,
  orderActiveTasksForSourceFilter,
  type L1EmployeeFilter,
  type L1SourceFilter,
} from './osV2Logic';

export interface OsV2EmployeeSpaceProps {
  sortedEmployees: EmployeePost[];
  sessionsByEmployee: Map<string, WorkbenchSession[]>;
  pendingDecisionEmployeeIds: Set<string>;
  independentCount: number;
  loading: boolean;
  error: string | null;
  onSelectEmployee: (employeeId: string) => void;
  onSelectTask?: (sessionId: string, employeeId: string, task?: EmployeeActiveTask) => void;
  onOpenIndependent: () => void;
  onCreateEmployee: () => void;
  onEditEmployee: (emp: EmployeePost) => void;
  onChangeAvatar: (emp: EmployeePost) => void;
  onReload: () => void;
}

const MAX_VISIBLE_ACTIVE_TASKS = 2;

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

export default function OsV2EmployeeSpace({
  sortedEmployees,
  sessionsByEmployee,
  pendingDecisionEmployeeIds,
  independentCount,
  loading,
  error,
  onSelectEmployee,
  onSelectTask,
  onOpenIndependent,
  onCreateEmployee,
  onEditEmployee,
  onChangeAvatar,
  onReload,
}: OsV2EmployeeSpaceProps) {
  const { t } = useTranslation();
  const showToast = useUIStore((s) => s.showToast);

  const [filter, setFilter] = useState<L1EmployeeFilter>('all');
  const [sourceFilter, setSourceFilter] = useState<L1SourceFilter>('all');
  const [query, setQuery] = useState('');
  const [openMenuId, setOpenMenuId] = useState<string | null>(null);
  const [syncingId, setSyncingId] = useState<string | null>(null);

  useEffect(() => {
    if (!openMenuId) return;
    const onClose = () => setOpenMenuId(null);
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') setOpenMenuId(null);
    };
    document.addEventListener('click', onClose);
    document.addEventListener('keydown', onKey);
    return () => {
      document.removeEventListener('click', onClose);
      document.removeEventListener('keydown', onKey);
    };
  }, [openMenuId]);

  // 1) 来源筛选范围：与状态筛选条联动，保持四档计数恒等于当前来源下员工总数
  const sourceScopedEmployees = useMemo(() => {
    if (sourceFilter === 'all') return sortedEmployees;
    return sortedEmployees.filter((emp) =>
      matchesEmployeeSourceFilter(
        emp,
        sessionsByEmployee.get(emp.member_post_id) ?? [],
        sourceFilter
      )
    );
  }, [sortedEmployees, sessionsByEmployee, sourceFilter]);

  const counts = useMemo(
    () =>
      computeL1BucketCounts(
        sourceScopedEmployees,
        sessionsByEmployee,
        pendingDecisionEmployeeIds
      ),
    [sourceScopedEmployees, sessionsByEmployee, pendingDecisionEmployeeIds]
  );

  // 2) 状态筛选 + 搜索（支持按员工名、职责、在办任务标题、来源标签与调用方搜索）
  const filteredEmployees = useMemo(() => {
    const q = query.trim().toLowerCase();
    return sourceScopedEmployees.filter((emp) => {
      const empSessions = sessionsByEmployee.get(emp.member_post_id) ?? [];
      if (filter !== 'all') {
        const bucket = classifyEmployeeBucket(
          emp,
          empSessions,
          pendingDecisionEmployeeIds
        );
        if (bucket !== filter) return false;
      }
      if (!q) return true;
      const activeTasks = getEmployeeActiveTasks(emp, empSessions);
      const taskTokens = activeTasks.flatMap((task) => [
        task.title,
        task.work_source_label,
        task.caller_employee_title ?? '',
        task.channel_label ?? '',
        task.schedule_name ?? '',
        task.clone_label ?? '',
      ]);
      const hay = [
        emp.title,
        emp.member_post_id,
        emp.description,
        emp.work_scope,
        ...(emp.knowledge_domains ?? []),
        ...(emp.recipes ?? []),
        ...taskTokens,
      ]
        .join(' ')
        .toLowerCase();
      return hay.includes(q);
    });
  }, [
    sourceScopedEmployees,
    sessionsByEmployee,
    pendingDecisionEmployeeIds,
    filter,
    query,
  ]);

  // 3) 真运转置顶分区 vs 下方待命静默分区
  const {
    activeEmployees,
    standbyEmployees,
    activeZoneTaskCount,
    activeZoneDecisionCount,
    activeZoneSourceMeta,
    standbyRecentCount,
    standbyZeroCount,
  } = useMemo(() => {
    const activeList: EmployeePost[] = [];
    const standbyList: EmployeePost[] = [];
    let zoneTasks = 0;
    let zoneDecisions = 0;
    let sRecent = 0;
    let sZero = 0;
    const srcTotals = { human: 0, dispatch: 0, channel: 0, schedule: 0, clone: 0 };
    const channelLabels = new Set<string>();

    for (const emp of filteredEmployees) {
      const empSessions = sessionsByEmployee.get(emp.member_post_id) ?? [];
      const bucket = classifyEmployeeBucket(
        emp,
        empSessions,
        pendingDecisionEmployeeIds
      );
      if (bucket === 'decision' || bucket === 'running') {
        activeList.push(emp);
        zoneTasks += getEmployeeActiveSessions(emp, empSessions);
        zoneDecisions += getEmployeePendingDecisionCount(
          emp,
          empSessions,
          pendingDecisionEmployeeIds
        );
        const empSrc = getEmployeeActiveSourceCounts(emp, empSessions);
        srcTotals.human += empSrc.human;
        srcTotals.dispatch += empSrc.dispatch;
        srcTotals.channel += empSrc.channel;
        srcTotals.schedule += empSrc.schedule;
        srcTotals.clone += empSrc.clone;
        for (const task of getEmployeeActiveTasks(emp, empSessions)) {
          if (task.work_source === 'channel') {
            const label = (task.channel_label || task.work_source_label || '').trim();
            if (label) channelLabels.add(label);
          }
        }
      } else {
        standbyList.push(emp);
        if (bucket === 'recent') sRecent += 1;
        else sZero += 1;
      }
    }

    const metaParts: string[] = [];
    if (srcTotals.human > 0) {
      metaParts.push(t('osV2.l1.secSource.direct', { n: srcTotals.human }));
    }
    if (srcTotals.dispatch > 0) {
      metaParts.push(t('osV2.l1.secSource.dispatch', { n: srcTotals.dispatch }));
    }
    if (srcTotals.channel > 0) {
      const singleChannelLabel =
        channelLabels.size === 1 ? Array.from(channelLabels)[0] : null;
      metaParts.push(
        singleChannelLabel
          ? `${singleChannelLabel} ${srcTotals.channel}`
          : t('osV2.l1.secSource.channel', { n: srcTotals.channel })
      );
    }
    if (srcTotals.schedule > 0) {
      metaParts.push(t('osV2.l1.secSource.schedule', { n: srcTotals.schedule }));
    }
    if (srcTotals.clone > 0) {
      metaParts.push(t('osV2.l1.secSource.clone', { n: srcTotals.clone }));
    }

    return {
      activeEmployees: activeList,
      standbyEmployees: standbyList,
      activeZoneTaskCount: zoneTasks,
      activeZoneDecisionCount: zoneDecisions,
      activeZoneSourceMeta: metaParts.join(' · '),
      standbyRecentCount: sRecent,
      standbyZeroCount: sZero,
    };
  }, [filteredEmployees, sessionsByEmployee, pendingDecisionEmployeeIds, t]);

  const handleSyncLedger = async (emp: EmployeePost) => {
    setOpenMenuId(null);
    if (syncingId) return;
    setSyncingId(emp.member_post_id);
    try {
      await syncEmployeeLedger(emp.member_post_id, true);
      showToast(t('osV2.l1.syncDone', { title: emp.title }), 'success');
      onReload();
    } catch (e) {
      showToast(
        t('osV2.l1.syncFailed', {
          reason: e instanceof Error ? e.message : String(e),
        }),
        'error'
      );
    } finally {
      setSyncingId(null);
    }
  };

  const resolveTaskSourceLabel = (task: EmployeeActiveTask): string => {
    if (task.work_source === 'clone' && task.clone_label) {
      return `${t('osV2.l1.sourceTag.clone')} · ${task.clone_label}`;
    }
    const raw = (task.work_source_label || '').trim();
    if (raw) return raw;
    if (task.work_source === 'dispatch' && (task.caller_employee_title || task.caller_employee_id)) {
      return t('osV2.l2.crossCallFrom', {
        caller: task.caller_employee_title || task.caller_employee_id,
      });
    }
    if (task.work_source === 'channel' && task.channel_label) {
      return task.channel_label;
    }
    return t(`osV2.l1.sourceTag.${task.work_source}`);
  };

  const buildActiveFooterLeft = (
    emp: EmployeePost,
    empSessions: WorkbenchSession[],
    total: number
  ): string => {
    const src = getEmployeeActiveSourceCounts(emp, empSessions);
    const workerCount = getEmployeeRunningWorkerCount(emp, empSessions);
    const parts: string[] = [];
    if (src.human > 0) parts.push(t('osV2.l1.footCount.direct', { n: src.human }));
    if (src.dispatch > 0) parts.push(t('osV2.l1.footCount.dispatch', { n: src.dispatch }));
    if (src.channel > 0) parts.push(t('osV2.l1.footCount.channel', { n: src.channel }));
    if (src.schedule > 0) parts.push(t('osV2.l1.footCount.schedule', { n: src.schedule }));
    if (src.clone > 0) parts.push(t('osV2.l1.footCount.clone', { n: src.clone }));
    if (workerCount > 0) parts.push(t('osV2.l1.footCount.worker', { n: workerCount }));
    if (total > 0) {
      parts.push(t('osV2.l1.totalSessionsOnly', { total }));
    }
    return parts.length > 0 ? parts.join(' · ') : t('osV2.l1.noSessionsYet');
  };

  const filterButtons: Array<{
    id: L1EmployeeFilter;
    label: string;
    count: number;
    dot?: 'amber' | 'green';
  }> = [
    { id: 'all', label: t('osV2.l1.all'), count: counts.all },
    { id: 'decision', label: t('osV2.l1.decision'), count: counts.decision, dot: 'amber' },
    { id: 'running', label: t('osV2.l1.running'), count: counts.running, dot: 'green' },
    { id: 'recent', label: t('osV2.l1.recent'), count: counts.recent },
    { id: 'zero', label: t('osV2.l1.zero'), count: counts.zero },
  ];

  const sourceButtons: Array<{ id: L1SourceFilter; label: string }> = [
    { id: 'all', label: t('osV2.l1.sourceAll') },
    { id: 'direct', label: t('osV2.l1.sourceDirect') },
    { id: 'dispatch', label: t('osV2.l1.sourceDispatch') },
    { id: 'channel_or_schedule', label: t('osV2.l1.sourceChannelSchedule') },
  ];

  const renderEmployeeCard = (emp: EmployeePost) => {
    const empSessions = sessionsByEmployee.get(emp.member_post_id) ?? [];
    const bucket = classifyEmployeeBucket(
      emp,
      empSessions,
      pendingDecisionEmployeeIds
    );
    const isActiveDesk = bucket === 'decision' || bucket === 'running';
    const total = getEmployeeTotalSessions(emp, empSessions);
    const active = getEmployeeActiveSessions(emp, empSessions);
    const pendingCount = getEmployeePendingDecisionCount(
      emp,
      empSessions,
      pendingDecisionEmployeeIds
    );
    const latestMs = getEmployeeLatestActivityMs(emp, empSessions);
    const desc = (emp.description || emp.work_scope || '').trim();
    const isMenuOpen = openMenuId === emp.member_post_id;
    const isSyncing = syncingId === emp.member_post_id;

    const orderedTasks = isActiveDesk
      ? orderActiveTasksForSourceFilter(
          getEmployeeActiveTasks(emp, empSessions),
          sourceFilter
        )
      : [];
    const visibleTasks = orderedTasks.slice(0, MAX_VISIBLE_ACTIVE_TASKS);
    const overflowCount = Math.max(
      orderedTasks.length - visibleTasks.length,
      visibleTasks.length > 0 ? active - visibleTasks.length : 0
    );

    const badge =
      bucket === 'decision' ? (
        <span className="v2-badge amber" data-testid={`v2-emp-badge-${emp.member_post_id}`}>
          <span className="v2-dot amber" />
          {pendingCount > 0
            ? t('osV2.l1.decisionBadge', { n: pendingCount })
            : t('osV2.l1.statusDecision')}
        </span>
      ) : bucket === 'running' ? (
        <span className="v2-badge green" data-testid={`v2-emp-badge-${emp.member_post_id}`}>
          <span className="v2-dot green" />
          {t('osV2.l1.activeBadge', { n: Math.max(1, active) })}
        </span>
      ) : bucket === 'recent' ? (
        <span className="v2-badge" data-testid={`v2-emp-badge-${emp.member_post_id}`}>
          {t('osV2.l1.statusRecent')}
        </span>
      ) : (
        <span className="v2-badge" data-testid={`v2-emp-badge-${emp.member_post_id}`}>
          {t('osV2.l1.statusZero')}
        </span>
      );

    return (
      <div
        key={emp.member_post_id}
        role="button"
        tabIndex={0}
        className={`v2-tile is-clickable v2-emp-card ${
          bucket === 'decision'
            ? 'is-active-desk has-decision'
            : bucket === 'running'
              ? 'is-active-desk is-running-desk'
              : bucket === 'zero'
                ? 'is-standby is-zero'
                : 'is-standby'
        }`}
        data-testid={`v2-emp-card-${emp.member_post_id}`}
        data-bucket={bucket}
        onClick={() => onSelectEmployee(emp.member_post_id)}
        onKeyDown={(e) => {
          if (e.target !== e.currentTarget) return;
          if (e.key === 'Enter' || e.key === ' ') {
            e.preventDefault();
            onSelectEmployee(emp.member_post_id);
          }
        }}
      >
        <div className="v2-emp-head">
          <div className="v2-emp-avatar-wrap">
            <EmployeeAvatar
              employeeId={emp.member_post_id}
              avatar={emp.avatar_resolved}
              size={40}
              ariaLabel={emp.title}
            />
            {isActiveDesk ? (
              <span
                className={`v2-emp-avatar-dot ${bucket === 'decision' ? 'amber' : 'green'}`}
                aria-hidden="true"
              />
            ) : null}
          </div>

          <div className="v2-emp-head-right">
            {badge}
            <button
              type="button"
              className="v2-emp-more-btn"
              data-testid={`v2-emp-more-${emp.member_post_id}`}
              aria-label={t('workbench.menu.button')}
              onClick={(e) => {
                e.stopPropagation();
                setOpenMenuId((cur) =>
                  cur === emp.member_post_id ? null : emp.member_post_id
                );
              }}
            >
              <MoreHorizontal size={15} strokeWidth={1.7} />
            </button>

            {isMenuOpen ? (
              <div
                className="v2-emp-menu"
                onClick={(e) => e.stopPropagation()}
                data-testid={`v2-emp-menu-${emp.member_post_id}`}
              >
                <button
                  type="button"
                  className="v2-pop-item"
                  onClick={() => {
                    setOpenMenuId(null);
                    onEditEmployee(emp);
                  }}
                >
                  <span className="v2-pop-item-left">
                    <SlidersHorizontal size={14} strokeWidth={1.6} />
                    <span>{t('osV2.l1.editPost')}</span>
                  </span>
                </button>
                <button
                  type="button"
                  className="v2-pop-item"
                  onClick={() => {
                    setOpenMenuId(null);
                    onChangeAvatar(emp);
                  }}
                >
                  <span className="v2-pop-item-left">
                    <Image size={14} strokeWidth={1.6} />
                    <span>{t('osV2.l1.changeAvatar')}</span>
                  </span>
                </button>
                <button
                  type="button"
                  className="v2-pop-item"
                  disabled={isSyncing}
                  onClick={() => void handleSyncLedger(emp)}
                >
                  <span className="v2-pop-item-left">
                    <RefreshCw
                      size={14}
                      strokeWidth={1.6}
                      className={isSyncing ? 'cs-spin' : undefined}
                    />
                    <span>
                      {isSyncing ? t('osV2.l1.syncingLedger') : t('osV2.l1.syncLedger')}
                    </span>
                  </span>
                </button>
              </div>
            ) : null}
          </div>
        </div>

        <div className="v2-emp-name" title={emp.title}>
          {emp.title}
        </div>

        {isActiveDesk && visibleTasks.length > 0 ? (
          <div
            className="v2-live-slot"
            data-testid={`v2-emp-live-slot-${emp.member_post_id}`}
          >
            {visibleTasks.map((task) => {
              const taskTitle = cleanV2TextTitle(task.title, task.session_id);
              const srcLabel = resolveTaskSourceLabel(task);
              const glyph = sourceTagGlyph(task.work_source);
              const tagMod = sourceTagModifier(task.work_source);

              const taskRunning =
                task.status === 'running' ||
                task.lifecycle_state === 'running' ||
                task.lifecycle_state === 'queued' ||
                Boolean(task.has_running_worker) ||
                task.running_worker_count > 0 ||
                task.running_collab_count > 0;
              const taskWaitingDecision = !taskRunning && task.need_decision === true;

              return (
                <button
                  key={task.session_id}
                  type="button"
                  className="v2-live-task-row"
                  data-testid={`v2-emp-task-${task.session_id}`}
                  data-work-source={task.work_source}
                  onClick={(e) => {
                    e.stopPropagation();
                    if (onSelectTask) {
                      onSelectTask(task.session_id, emp.member_post_id, task);
                    } else {
                      onSelectEmployee(emp.member_post_id);
                    }
                  }}
                  onKeyDown={(e) => {
                    if (e.key === 'Enter' || e.key === ' ') {
                      e.stopPropagation();
                    }
                  }}
                >
                  <div className="v2-live-task-top">
                    <span
                      className={`v2-live-task-dot ${taskWaitingDecision ? 'amber' : 'green'}`}
                      aria-hidden="true"
                    />
                    <span className="v2-live-task-title" title={taskTitle}>
                      {taskTitle}
                    </span>
                    <span className="v2-live-task-chev" aria-hidden="true">
                      ›
                    </span>
                  </div>
                  <div className="v2-live-task-tags">
                    <span className={`v2-src-tag ${tagMod}`}>
                      {task.work_source === 'clone' ? (
                        <span className="v2-sub-dot" aria-hidden="true" />
                      ) : glyph ? (
                        <span className="v2-src-glyph" aria-hidden="true">
                          {glyph}
                        </span>
                      ) : null}
                      <span>{srcLabel}</span>
                    </span>
                    {task.running_collab_count > 0 ? (
                      <span
                        className="v2-src-tag is-sub"
                        data-testid={`v2-emp-task-collab-${task.session_id}`}
                      >
                        <span className="v2-sub-dot" aria-hidden="true" />
                        <span>{t('osV2.l1.subCollab', { n: task.running_collab_count })}</span>
                      </span>
                    ) : null}
                    {task.running_worker_count > 0 ? (
                      <span
                        className="v2-src-tag is-sub"
                        data-testid={`v2-emp-task-worker-${task.session_id}`}
                      >
                        <span className="v2-sub-dot" aria-hidden="true" />
                        <span>{t('osV2.l1.subWorker', { n: task.running_worker_count })}</span>
                      </span>
                    ) : null}
                  </div>
                </button>
              );
            })}

            {overflowCount > 0 ? (
              <button
                type="button"
                className="v2-live-task-more"
                data-testid={`v2-emp-task-more-${emp.member_post_id}`}
                onClick={(e) => {
                  e.stopPropagation();
                  onSelectEmployee(emp.member_post_id);
                }}
              >
                <span>{t('osV2.l1.overflowMoreTasks', { n: overflowCount })}</span>
                <span className="v2-live-task-chev" aria-hidden="true">
                  ›
                </span>
              </button>
            ) : null}
          </div>
        ) : desc ? (
          <div className="v2-emp-desc" title={desc}>
            {desc}
          </div>
        ) : null}

        <div className="v2-emp-foot">
          <span className="v2-emp-foot-l" data-testid={`v2-emp-foot-${emp.member_post_id}`}>
            {isActiveDesk
              ? buildActiveFooterLeft(emp, empSessions, total)
              : total > 0
                ? t('osV2.l1.totalSessionsOnly', { total })
                : t('osV2.l1.noSessionsYet')}
          </span>
          <span className={`v2-emp-foot-r ${isActiveDesk ? 'is-live' : ''}`}>
            {latestMs > 0 ? shortAge(latestMs) : '—'}
          </span>
        </div>
      </div>
    );
  };

  return (
    <div className="v2-container" data-testid="v2-l1-employee-space">
      <div className="v2-l1-toolbar">
        <div className="v2-l1-filter-left">
          <div className="v2-l1-seg" role="tablist" aria-label="Employee status filter">
            {filterButtons.map((btn) => (
              <button
                key={btn.id}
                type="button"
                role="tab"
                aria-selected={filter === btn.id}
                className={`v2-l1-seg-btn ${filter === btn.id ? 'active' : ''} ${
                  btn.id === 'running' && btn.count > 0 ? 'is-green' : ''
                }`}
                data-testid={`v2-l1-filter-${btn.id}`}
                onClick={() => setFilter(btn.id)}
              >
                {btn.dot ? (
                  <span
                    className={`v2-dot ${btn.dot}`}
                    style={btn.count === 0 ? { opacity: 0.45 } : undefined}
                  />
                ) : null}
                <span>{btn.label}</span>
                <span className="v2-l1-seg-cnt" data-testid={`v2-l1-count-${btn.id}`}>
                  {btn.count}
                </span>
              </button>
            ))}
          </div>

          <div
            className="v2-l1-src-seg"
            role="tablist"
            aria-label="Work source filter"
            data-testid="v2-l1-source-filter"
          >
            {sourceButtons.map((btn) => (
              <button
                key={btn.id}
                type="button"
                role="tab"
                aria-selected={sourceFilter === btn.id}
                className={`v2-l1-src-btn ${sourceFilter === btn.id ? 'active' : ''}`}
                data-testid={`v2-l1-source-${btn.id}`}
                onClick={() => setSourceFilter(btn.id)}
              >
                {btn.label}
              </button>
            ))}
          </div>
        </div>

        <div className="v2-l1-actions">
          <div className="v2-inline-search">
            <Search size={13} strokeWidth={1.6} className="v2-inline-search-icon" />
            <input
              type="text"
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              placeholder={t('osV2.l1.searchPlaceholder')}
              data-testid="v2-l1-search"
            />
          </div>

          <button
            type="button"
            className="v2-btn"
            data-testid="v2-l1-independent-btn"
            onClick={onOpenIndependent}
          >
            <MessageSquare size={14} strokeWidth={1.6} />
            <span>{t('osV2.l1.independentSessions', { n: independentCount })}</span>
          </button>

          <button
            type="button"
            className="v2-btn primary"
            data-testid="v2-l1-new-employee-btn"
            onClick={onCreateEmployee}
          >
            <Plus size={14} strokeWidth={1.8} />
            <span>{t('osV2.l1.newEmployee')}</span>
          </button>
        </div>
      </div>

      {error ? (
        <div
          className="v2-tile"
          style={{ padding: '12px 16px', marginBottom: 14, borderColor: 'var(--v2-danger-border)' }}
        >
          <span style={{ color: 'var(--v2-danger)', fontSize: 13 }}>{error}</span>
        </div>
      ) : null}

      {loading && sortedEmployees.length === 0 ? (
        <div
          className="v2-tile"
          style={{ padding: 40, display: 'flex', alignItems: 'center', justifyContent: 'center', gap: 10 }}
        >
          <Loader2 size={16} className="cs-spin" />
          <span style={{ color: 'var(--text-muted)' }}>{t('common.loading')}</span>
        </div>
      ) : filteredEmployees.length === 0 ? (
        <div
          className="v2-tile"
          style={{ padding: 48, textAlign: 'center', color: 'var(--text-muted)' }}
          data-testid="v2-l1-empty"
        >
          <Briefcase size={24} style={{ margin: '0 auto 10px', opacity: 0.6 }} />
          <div>{t('osV2.l1.emptyMatch')}</div>
        </div>
      ) : (
        <div data-testid="v2-l1-grid">
          {activeEmployees.length > 0 ? (
            <section data-testid="v2-l1-active-section">
              <div className="v2-l1-sec-hd">
                <div className="v2-l1-sec-title" data-testid="v2-l1-active-section-title">
                  <span
                    className={`v2-dot ${
                      activeZoneDecisionCount > 0 && activeZoneTaskCount === activeZoneDecisionCount
                        ? 'amber'
                        : 'green'
                    }`}
                  />
                  <span>
                    {activeZoneDecisionCount > 0
                      ? t('osV2.l1.sectionActiveWithDecision', {
                          employees: activeEmployees.length,
                          tasks: activeZoneTaskCount,
                          decisions: activeZoneDecisionCount,
                        })
                      : t('osV2.l1.sectionActive', {
                          employees: activeEmployees.length,
                          tasks: activeZoneTaskCount,
                        })}
                  </span>
                </div>
                {activeZoneSourceMeta ? (
                  <div className="v2-l1-sec-meta" data-testid="v2-l1-active-section-meta">
                    {activeZoneSourceMeta}
                  </div>
                ) : null}
              </div>

              <div className="v2-emp-grid" data-testid="v2-l1-active-grid">
                {activeEmployees.map(renderEmployeeCard)}
              </div>
            </section>
          ) : null}

          {standbyEmployees.length > 0 ? (
            <section data-testid="v2-l1-standby-section">
              <div
                className={`v2-l1-sec-hd ${activeEmployees.length > 0 ? 'is-standby' : ''}`}
              >
                <div className="v2-l1-sec-title is-muted" data-testid="v2-l1-standby-section-title">
                  <span>{t('osV2.l1.sectionStandby', { count: standbyEmployees.length })}</span>
                </div>
                <div className="v2-l1-sec-meta" data-testid="v2-l1-standby-section-meta">
                  {t('osV2.l1.sectionStandbyMeta', {
                    recent: standbyRecentCount,
                    zero: standbyZeroCount,
                  })}
                </div>
              </div>

              <div className="v2-emp-grid" data-testid="v2-l1-standby-grid">
                {standbyEmployees.map(renderEmployeeCard)}
              </div>
            </section>
          ) : null}
        </div>
      )}
    </div>
  );
}
