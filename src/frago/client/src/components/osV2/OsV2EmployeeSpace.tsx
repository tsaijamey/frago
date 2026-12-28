/**
 * OsV2EmployeeSpace — Employee L1 员工平铺画布（PM-RELEASE-20261228-OS2-MENU-CREW-L2-1）。
 *
 * 严格对齐全站去噪与 1440 首屏三层秩序定稿（06/07 视觉参考图）：
 * - 单行 6 档互斥闭环筛选（全部 / 待拍板 / 运转中 / 今日干过活 / 更早 / 未用），五档之和恒等于全部；
 * - 三层清晰秩序：① 待拍板与运转中 → ② 今日已交付（默认精选前 4 位 + 居中展开其余 N 位玻璃胶囊） → ③ 待命与更早（静默名片）；
 * - 彻底清零 `(quiet cards · no stale badges)`、待命卡灰底 `Idle`、默认基线 `你安排的`、底栏重复来源词；
 * - 未读交付青点纯函数消费 BrowserLedgerStore 本地 `viewedAtBySessionId`，点击任务行直达 L3 并自动消点。
 */

import { useEffect, useMemo, useState } from 'react';
import { useTranslation } from 'react-i18next';
import {
  Briefcase,
  ChevronDown,
  ChevronUp,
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
import { isSessionRunningProjection } from '@/ontology/runtime';
import { useUIStore } from '@/stores/uiStore';
import EmployeeAvatar from '@/components/employees/EmployeeAvatar';
import { shortAge } from '@/components/sessionWorkbench/SessionItem';
import {
  classifyEmployeeBucket,
  cleanV2TextTitle,
  computeL1BucketCounts,
  formatClockHm,
  getEmployeeActiveSessions,
  getEmployeeActiveTasks,
  getEmployeeLatestActivityMs,
  getEmployeePendingDecisionCount,
  getEmployeeTodayDeliveredTasks,
  getEmployeeTotalSessions,
  matchesEmployeeSourceFilter,
  orderActiveTasksForSourceFilter,
  type L1EmployeeFilter,
  type L1SourceFilter,
  type TodayDeliveredItem,
} from './osV2Logic';

export interface OsV2EmployeeSpaceProps {
  sortedEmployees: EmployeePost[];
  sessionsByEmployee: Map<string, WorkbenchSession[]>;
  pendingDecisionEmployeeIds: Set<string>;
  viewedAtBySessionId?: Readonly<Record<string, number>>;
  independentCount: number;
  loading: boolean;
  error: string | null;
  onSelectEmployee: (employeeId: string) => void;
  onSelectTask?: (sessionId: string, employeeId: string, task?: EmployeeActiveTask) => void;
  onSelectSession?: (sessionId: string, employeeId: string, session?: WorkbenchSession | null) => void;
  onOpenIndependent: () => void;
  onCreateEmployee: () => void;
  onEditEmployee: (emp: EmployeePost) => void;
  onChangeAvatar: (emp: EmployeePost) => void;
  onReload: () => void;
}

const MAX_VISIBLE_ACTIVE_TASKS = 2;
const MAX_VISIBLE_TODAY_TASKS = 2;
const DEFAULT_TODAY_EMPLOYEES_SHOWN = 4;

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
  viewedAtBySessionId,
  independentCount,
  loading,
  error,
  onSelectEmployee,
  onSelectTask,
  onSelectSession,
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
  const [todayExpanded, setTodayExpanded] = useState(false);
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

  // 1) 来源筛选范围：与 6 档状态筛选条联动，保持五主桶之和恒等于当前来源下员工总数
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

  // 2) 状态筛选 + 搜索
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
      const todayTasks = getEmployeeTodayDeliveredTasks(
        emp,
        empSessions,
        viewedAtBySessionId
      );
      const taskTokens = [
        ...activeTasks.flatMap((task) => [
          task.title,
          task.work_source_label,
          task.caller_employee_title ?? '',
          task.channel_label ?? '',
          task.schedule_name ?? '',
          task.clone_label ?? '',
        ]),
        ...todayTasks.flatMap((task) => [
          task.title,
          task.work_source_label,
          task.caller_employee_title ?? '',
          task.channel_label ?? '',
        ]),
      ];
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
    viewedAtBySessionId,
    filter,
    query,
  ]);

  // 3) 三层秩序分区：待拍板与运转中 -> 今日已交付 -> 待命与更早
  const {
    activeEmployees,
    todayEmployees,
    standbyEmployees,
    activeDecisionEmpCount,
    activeRunningEmpCount,
  } = useMemo(() => {
    const activeList: EmployeePost[] = [];
    const todayList: EmployeePost[] = [];
    const standbyList: EmployeePost[] = [];
    let decisionEmps = 0;
    let runningEmps = 0;

    for (const emp of filteredEmployees) {
      const empSessions = sessionsByEmployee.get(emp.member_post_id) ?? [];
      const bucket = classifyEmployeeBucket(
        emp,
        empSessions,
        pendingDecisionEmployeeIds
      );
      if (bucket === 'decision' || bucket === 'running') {
        activeList.push(emp);
        if (bucket === 'decision') decisionEmps += 1;
        else runningEmps += 1;
      } else if (bucket === 'today') {
        todayList.push(emp);
      } else {
        standbyList.push(emp);
      }
    }

    return {
      activeEmployees: activeList,
      todayEmployees: todayList,
      standbyEmployees: standbyList,
      activeDecisionEmpCount: decisionEmps,
      activeRunningEmpCount: runningEmps,
    };
  }, [filteredEmployees, sessionsByEmployee, pendingDecisionEmployeeIds]);

  const showAllToday =
    todayExpanded || filter === 'today' || query.trim().length > 0;
  const visibleTodayEmployees = showAllToday
    ? todayEmployees
    : todayEmployees.slice(0, DEFAULT_TODAY_EMPLOYEES_SHOWN);
  const hiddenTodayCount = Math.max(0, todayEmployees.length - visibleTodayEmployees.length);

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

  /** 非默认来源微标解析：默认基线 `human`（你安排的 / Direct）彻底静默去噪，仅非默认来源渲染标签。 */
  const resolveNonDefaultSourceLabel = (task: {
    work_source: EmployeeWorkSource;
    work_source_label: string;
    caller_employee_title?: string | null;
    caller_employee_id?: string | null;
    channel_label?: string | null;
    clone_label?: string | null;
  }): string | null => {
    if (task.work_source === 'human') return null;
    if (task.work_source === 'clone' && task.clone_label) {
      return `${t('osV2.l1.sourceTag.clone')} · ${task.clone_label}`;
    }
    const raw = (task.work_source_label || '').trim();
    if (raw) return raw;
    if (
      task.work_source === 'dispatch' &&
      (task.caller_employee_title || task.caller_employee_id)
    ) {
      return t('osV2.l2.crossCallFrom', {
        caller: task.caller_employee_title || task.caller_employee_id,
      });
    }
    if (task.work_source === 'channel' && task.channel_label) {
      return task.channel_label;
    }
    return t(`osV2.l1.sourceTag.${task.work_source}`);
  };

  const filterButtons: Array<{
    id: L1EmployeeFilter;
    label: string;
    count: number;
    dot?: 'amber' | 'green' | 'receipt';
  }> = [
    { id: 'all', label: t('osV2.l1.all'), count: counts.all },
    { id: 'decision', label: t('osV2.l1.decision'), count: counts.decision, dot: 'amber' },
    { id: 'running', label: t('osV2.l1.running'), count: counts.running, dot: 'green' },
    { id: 'today', label: t('osV2.l1.today'), count: counts.today, dot: 'receipt' },
    { id: 'earlier', label: t('osV2.l1.earlier'), count: counts.earlier },
    { id: 'zero', label: t('osV2.l1.zero'), count: counts.zero },
  ];

  const sourceButtons: Array<{ id: L1SourceFilter; label: string }> = [
    { id: 'all', label: t('osV2.l1.sourceAll') },
    { id: 'direct', label: t('osV2.l1.sourceDirect') },
    { id: 'dispatch', label: t('osV2.l1.sourceDispatch') },
    { id: 'channel_or_schedule', label: t('osV2.l1.sourceChannelSchedule') },
  ];

  const renderCardMenu = (emp: EmployeePost) => {
    const isMenuOpen = openMenuId === emp.member_post_id;
    const isSyncing = syncingId === emp.member_post_id;
    return (
      <>
        <button
          type="button"
          className="v2-emp-more-btn"
          data-testid={`v2-emp-more-${emp.member_post_id}`}
          title={t('workbench.menu.button')}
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
      </>
    );
  };

  const renderEmployeeCard = (emp: EmployeePost) => {
    const empSessions = sessionsByEmployee.get(emp.member_post_id) ?? [];
    const bucket = classifyEmployeeBucket(
      emp,
      empSessions,
      pendingDecisionEmployeeIds
    );
    const isActiveDesk = bucket === 'decision' || bucket === 'running';
    const isTodayDesk = bucket === 'today';
    const total = getEmployeeTotalSessions(emp, empSessions);
    const active = getEmployeeActiveSessions(emp, empSessions);
    const pendingCount = getEmployeePendingDecisionCount(
      emp,
      empSessions,
      pendingDecisionEmployeeIds
    );
    const latestMs = getEmployeeLatestActivityMs(emp, empSessions);
    const desc = (emp.description || emp.work_scope || '').trim();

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

    const todayItems: TodayDeliveredItem[] = isTodayDesk
      ? getEmployeeTodayDeliveredTasks(emp, empSessions, viewedAtBySessionId)
      : [];
    const visibleTodayItems = todayItems.slice(0, MAX_VISIBLE_TODAY_TASKS);
    const todayOverflowCount = Math.max(0, todayItems.length - visibleTodayItems.length);
    const latestTodayTs = todayItems[0]?.deliveryTs ?? latestMs;

    // 静默名片区（earlier / zero）彻底清零灰底 Idle / 待命 噪音胶囊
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
      ) : bucket === 'today' ? (
        <span className="v2-badge receipt" data-testid={`v2-emp-badge-${emp.member_post_id}`}>
          {t('osV2.l1.todayBadge', { n: Math.max(1, todayItems.length) })}
        </span>
      ) : null;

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
              : bucket === 'today'
                ? 'is-today-desk'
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
            {renderCardMenu(emp)}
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
              const nonDefaultSrcLabel = resolveNonDefaultSourceLabel(task);
              const glyph = sourceTagGlyph(task.work_source);
              const tagMod = sourceTagModifier(task.work_source);

              const taskRunning = isSessionRunningProjection(task);
              const taskWaitingDecision = !taskRunning && task.need_decision === true;
              const hasSubTags =
                Boolean(nonDefaultSrcLabel) ||
                task.running_collab_count > 0 ||
                task.running_worker_count > 0;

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
                  {hasSubTags ? (
                    <div className="v2-live-task-tags">
                      {nonDefaultSrcLabel ? (
                        <span className={`v2-src-tag ${tagMod}`}>
                          {task.work_source === 'clone' ? (
                            <span className="v2-sub-dot" aria-hidden="true" />
                          ) : glyph ? (
                            <span className="v2-src-glyph" aria-hidden="true">
                              {glyph}
                            </span>
                          ) : null}
                          <span>{nonDefaultSrcLabel}</span>
                        </span>
                      ) : null}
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
                  ) : null}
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
        ) : isTodayDesk && visibleTodayItems.length > 0 ? (
          <div
            className="v2-live-slot v2-today-slot"
            data-testid={`v2-emp-today-slot-${emp.member_post_id}`}
          >
            {visibleTodayItems.map((item) => {
              const nonDefaultSrcLabel = resolveNonDefaultSourceLabel(item);
              const glyph = sourceTagGlyph(item.work_source);
              const tagMod = sourceTagModifier(item.work_source);
              const clockStr = formatClockHm(item.deliveryTs);
              return (
                <button
                  key={item.session_id}
                  type="button"
                  className={`v2-live-task-row v2-today-task-row ${item.unread ? 'is-unread' : 'is-read'}`}
                  data-testid={`v2-emp-today-task-${item.session_id}`}
                  onClick={(e) => {
                    e.stopPropagation();
                    if (onSelectSession) {
                      onSelectSession(item.session_id, emp.member_post_id, item.session);
                    } else if (onSelectTask) {
                      onSelectTask(item.session_id, emp.member_post_id);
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
                      className={`v2-today-dot ${item.unread ? 'is-unread' : ''}`}
                      aria-hidden="true"
                    />
                    <span className="v2-live-task-title" title={item.title}>
                      {item.title}
                    </span>
                  </div>
                  <div className="v2-live-task-tags">
                    {nonDefaultSrcLabel ? (
                      <span className={`v2-src-tag ${tagMod}`}>
                        {glyph ? (
                          <span className="v2-src-glyph" aria-hidden="true">
                            {glyph}
                          </span>
                        ) : null}
                        <span>{nonDefaultSrcLabel}</span>
                      </span>
                    ) : null}
                    {clockStr ? <span className="v2-today-clock">{clockStr}</span> : null}
                  </div>
                </button>
              );
            })}
            {todayOverflowCount > 0 ? (
              <button
                type="button"
                className="v2-live-task-more"
                onClick={(e) => {
                  e.stopPropagation();
                  onSelectEmployee(emp.member_post_id);
                }}
              >
                <span>{t('osV2.l1.overflowMoreTasks', { n: todayOverflowCount })}</span>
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
            {total > 0
              ? t('osV2.l1.totalSessionsOnly', { total })
              : t('osV2.l1.noSessionsYet')}
          </span>
          <span
            className={`v2-emp-foot-r ${
              bucket === 'decision'
                ? 'is-amber'
                : bucket === 'running'
                  ? 'is-live'
                  : ''
            }`}
          >
            {isTodayDesk && latestTodayTs > 0
              ? formatClockHm(latestTodayTs)
              : latestMs > 0
                ? shortAge(latestMs)
                : '—'}
          </span>
        </div>
      </div>
    );
  };

  return (
    <div className="v2-container v2-container--l1" data-testid="v2-l1-employee-space">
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
          <div className="v2-inline-search v2-inline-search--slim">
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
            className="v2-btn v2-btn--compact"
            data-testid="v2-l1-independent-btn"
            onClick={onOpenIndependent}
          >
            <MessageSquare size={14} strokeWidth={1.6} />
            <span>{t('osV2.l1.independentSessions', { n: independentCount })}</span>
          </button>

          <button
            type="button"
            className="v2-btn primary v2-btn--compact"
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
          {/* 第一层：待拍板与运转中 */}
          {activeEmployees.length > 0 ? (
            <section data-testid="v2-l1-active-section">
              <div className="v2-l1-sec-hd">
                <div className="v2-l1-sec-title" data-testid="v2-l1-active-section-title">
                  <span
                    className={`v2-dot ${
                      activeDecisionEmpCount > 0 && activeRunningEmpCount === 0 ? 'amber' : 'green'
                    }`}
                  />
                  <span>
                    {t('osV2.l1.sectionActive', { employees: activeEmployees.length })}
                  </span>
                </div>
                <div className="v2-l1-sec-meta" data-testid="v2-l1-active-section-meta">
                  {t('osV2.l1.sectionActiveSummary', {
                    decisions: activeDecisionEmpCount,
                    running: activeRunningEmpCount,
                  })}
                </div>
              </div>

              <div className="v2-emp-grid" data-testid="v2-l1-active-grid">
                {activeEmployees.map(renderEmployeeCard)}
              </div>
            </section>
          ) : null}

          {/* 第二层：今日已交付（默认精选前 4 位 + 居中玻璃展开胶囊） */}
          {todayEmployees.length > 0 ? (
            <section data-testid="v2-l1-today-section">
              <div
                className={`v2-l1-sec-hd ${activeEmployees.length > 0 ? 'is-standby' : ''}`}
              >
                <div className="v2-l1-sec-title" data-testid="v2-l1-today-section-title">
                  <span className="v2-dot receipt" />
                  <span>{t('osV2.l1.sectionToday', { count: todayEmployees.length })}</span>
                </div>
                <div className="v2-l1-sec-meta">{t('osV2.l1.sectionTodayMeta')}</div>
              </div>

              <div className="v2-emp-grid" data-testid="v2-l1-today-grid">
                {visibleTodayEmployees.map(renderEmployeeCard)}
              </div>

              {todayEmployees.length > DEFAULT_TODAY_EMPLOYEES_SHOWN &&
              filter !== 'today' &&
              query.trim().length === 0 ? (
                <div className="v2-l1-today-expand-wrap">
                  <button
                    type="button"
                    className="v2-l1-today-expand-btn"
                    data-testid="v2-l1-today-expand-btn"
                    onClick={() => setTodayExpanded((v) => !v)}
                  >
                    <span>
                      {todayExpanded
                        ? t('osV2.l1.collapseTodayRest', {
                            n: todayEmployees.length - DEFAULT_TODAY_EMPLOYEES_SHOWN,
                          })
                        : t('osV2.l1.expandTodayRest', { n: hiddenTodayCount })}
                    </span>
                    {todayExpanded ? (
                      <ChevronUp size={13} strokeWidth={1.9} />
                    ) : (
                      <ChevronDown size={13} strokeWidth={1.9} />
                    )}
                  </button>
                </div>
              ) : null}
            </section>
          ) : null}

          {/* 第三层：待命与更早（静默名片，零噪音徽标） */}
          {standbyEmployees.length > 0 ? (
            <section data-testid="v2-l1-standby-section">
              <div
                className={`v2-l1-sec-hd ${
                  activeEmployees.length > 0 || todayEmployees.length > 0 ? 'is-standby' : ''
                }`}
              >
                <div
                  className="v2-l1-sec-title is-muted"
                  data-testid="v2-l1-standby-section-title"
                >
                  <span>{t('osV2.l1.sectionStandby', { count: standbyEmployees.length })}</span>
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
