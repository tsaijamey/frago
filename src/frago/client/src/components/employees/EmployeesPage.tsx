/**
 * EmployeesPage — 「员工」方形卡片网格驾驶舱、原地放大独立会话工作区与多员工交互浮窗队列。
 *
 * 严格落实 PM-RELEASE-20261202-EMPLOYEE-GRID-MODAL-1 四阶段：
 * 1. 顶部全局搜索（员工名/职责、名下会话标题高亮、知识域/配方）+ 状态筛选（全部/运行中/待拍板）+ 浮窗队列胶囊；
 * 2. 下方 3×N ~ 5×N 自适应方形员工卡片网格（大圆头像、右上角详情设置、左上角待拍板徽标、底部单行会话与绿点）；
 * 3. 点击卡片主体或底部单行会话原地放大展开（留在「员工」视图内，不跳全局 Sessions），左上角「← 返回员工网格」；
 * 4. 统一全站宽浮窗基准（`min(920px, 90vw)` × `min(84vh, 800px)`）：极简新建会话、两栏员工详情设置、
 *    多员工 FIFO 排队交互大浮窗（自减 SVG 圆环 + 决策后停表不关窗 + 平滑切换动画）。
 */

import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Briefcase, Clock, Loader2, Plus, RefreshCw } from 'lucide-react';
import PageHeader from '@/components/layout/PageHeader';
import EmptyState from '@/components/ui/EmptyState';
import { usePageStore } from '@/stores/pageStore';
import { useEmployeeList, type EmployeePost } from '@/hooks/useEmployees';
import { useWorkbenchSessions, type WorkbenchSession } from '@/hooks/useWorkbenchSessions';
import { useEmployeeModalQueue } from '@/hooks/useEmployeeModalQueue';
import { useAutoRefresh } from '@/hooks/useAutoRefresh';
import {
  resolveSessionEmployeeOwner,
  type EmployeeModalQueueItem,
} from '@/utils/employeeModalQueue';
import EmployeeCardGrid, { type EmployeeGridStatusFilter } from './EmployeeCardGrid';
import EmployeeFocusWorkspace from './EmployeeFocusWorkspace';
import EmployeeInteractiveModal from './EmployeeInteractiveModal';
import LaunchEmployeeDialog from './LaunchEmployeeDialog';
import EmployeeDetailDialog from './EmployeeDetailDialog';
import EmployeeAvatarModal from './EmployeeAvatarModal';

const REFRESH_MS = 30_000;

function employeeActiveCount(post: EmployeePost): number {
  return post.session_counts?.active ?? post.active_session_ids?.length ?? 0;
}

export default function EmployeesPage() {
  const { t } = useTranslation();
  const launchWorkbenchSession = usePageStore((s) => s.launchWorkbenchSession);
  const promoteSessionToToday = usePageStore((s) => s.promoteSessionToToday);
  const switchPage = usePageStore((s) => s.switchPage);

  const { employees, loading, error, reload: reloadEmployees } = useEmployeeList(true);
  const workbenchState = useWorkbenchSessions();

  const [searchQuery, setSearchQuery] = useState('');
  const [statusFilter, setStatusFilter] = useState<EmployeeGridStatusFilter>('all');

  // 原地放大聚焦态（留在「员工」视图内，不再跳走全局 Sessions）
  const [focusedEmpId, setFocusedEmpId] = useState<string | null>(null);
  const [focusedSessionId, setFocusedSessionId] = useState<string | null>(null);
  const gridScrollRef = useRef<HTMLDivElement | null>(null);
  const savedScrollTopRef = useRef(0);

  // 全站统一宽浮窗状态
  const [launchFor, setLaunchFor] = useState<EmployeePost | null>(null);
  const [detailFor, setDetailFor] = useState<EmployeePost | null>(null);
  const [avatarFor, setAvatarFor] = useState<EmployeePost | null>(null);
  const [creating, setCreating] = useState(false);

  const reloadAll = useCallback(() => {
    reloadEmployees();
    workbenchState.reload();
  }, [reloadEmployees, workbenchState]);

  useAutoRefresh(reloadAll, { intervalMs: REFRESH_MS });

  const employeeById = useMemo(() => {
    const map = new Map<string, EmployeePost>();
    for (const e of employees) map.set(e.member_post_id, e);
    return map;
  }, [employees]);

  const employeeTitles = useMemo(() => {
    const map = new Map<string, string>();
    for (const e of employees) map.set(e.member_post_id, e.title);
    return map;
  }, [employees]);

  // 按血缘链归集每个员工名下的主会话（卡片底部展示 + 聚焦区合并）
  const sessionsByEmployee = useMemo(() => {
    const map = new Map<string, WorkbenchSession[]>();
    const byId = new Map<string, WorkbenchSession>();
    for (const s of workbenchState.sessions) {
      byId.set(s.session_id, s);
    }
    for (const s of workbenchState.sessions) {
      // 卡片底部清单展示员工主任务与分支（不混入纯后台 worker）
      if (s.origin === 'worker') continue;
      const owner = resolveSessionEmployeeOwner(s, byId);
      if (!owner) continue;
      const list = map.get(owner.employeeId);
      if (list) list.push(s);
      else map.set(owner.employeeId, [s]);
    }
    return map;
  }, [workbenchState.sessions]);

  // 多员工交互浮窗 FIFO 排队状态机（严格守本体：仅最后 stop 交互卡 / 图片与流程图组件入队）
  const modalQueue = useEmployeeModalQueue({
    sessions: workbenchState.sessions,
    employeeTitles,
    enabled: true,
  });

  const runningCount = useMemo(
    () => employees.filter((e) => employeeActiveCount(e) > 0).length,
    [employees]
  );

  const focusedEmployee = useMemo(
    () => (focusedEmpId ? employeeById.get(focusedEmpId) ?? null : null),
    [focusedEmpId, employeeById]
  );

  const handleFocusEmployee = useCallback((post: EmployeePost, sessionId?: string) => {
    if (gridScrollRef.current) {
      savedScrollTopRef.current = gridScrollRef.current.scrollTop;
    }
    setFocusedEmpId(post.member_post_id);
    setFocusedSessionId(sessionId ?? null);
  }, []);

  const handleBackToGrid = useCallback(() => {
    setFocusedEmpId(null);
    setFocusedSessionId(null);
  }, []);

  // 多员工交互浮窗直达对应会话（PM-RELEASE-20261204-MODAL-GOTO-SESSION-1）：
  // 1. 统一按「收起至顶部胶囊（保留原队位）」处理；
  // 2. 所属员工主任务且匹配到在岗员工 -> 留在「员工」视图内原地展开并精准选中目标会话；
  // 3. 关联后台执行任务（worker）或未匹配到员工 -> 触发当日豁免置顶并跳转全局任务工作台打开。
  const handleGoToModalSession = useCallback(
    (item: EmployeeModalQueueItem) => {
      modalQueue.closeModal(true);
      const matchedEmployee =
        item.sourceType !== 'worker' ? employeeById.get(item.employeeId) ?? null : null;
      if (matchedEmployee) {
        handleFocusEmployee(matchedEmployee, item.sessionId);
        return;
      }
      promoteSessionToToday(item.sessionId);
      switchPage('session_workbench', item.sessionId);
    },
    [modalQueue, employeeById, handleFocusEmployee, promoteSessionToToday, switchPage]
  );

  // 返回网格后恢复之前的纵向滚动位置
  useEffect(() => {
    if (focusedEmpId === null && gridScrollRef.current && savedScrollTopRef.current > 0) {
      gridScrollRef.current.scrollTop = savedScrollTopRef.current;
    }
  }, [focusedEmpId]);

  const activeModalEmployee = modalQueue.activeItem
    ? employeeById.get(modalQueue.activeItem.employeeId) ?? null
    : null;

  return (
    <div className="flex min-h-0 flex-1 flex-col emp-page-header" data-testid="employees-page">
      {focusedEmployee ? (
        <EmployeeFocusWorkspace
          employee={focusedEmployee}
          workbenchSessions={sessionsByEmployee.get(focusedEmployee.member_post_id) ?? []}
          initialSessionId={focusedSessionId}
          pendingQueueIndex={modalQueue.getQueueIndexForEmployee(focusedEmployee.member_post_id)}
          onBackToGrid={handleBackToGrid}
          onOpenDetail={(post) => setDetailFor(post)}
          onLaunchSession={(post) => setLaunchFor(post)}
          onChangeAvatar={(post) => setAvatarFor(post)}
          onOpenPendingModal={(empId) => modalQueue.openByEmployeeId(empId)}
        />
      ) : (
        <>
          <PageHeader
            title={t('employees.page.title')}
            meta={
              loading && !employees.length
                ? undefined
                : runningCount > 0
                  ? t('employees.page.countWithRunning', {
                      n: employees.length,
                      running: runningCount,
                    })
                  : t('employees.page.count', { n: employees.length })
            }
            secondary={
              <>
                <button
                  type="button"
                  className="page-header-btn page-header-btn--icon"
                  onClick={reloadAll}
                  title={t('common.refresh')}
                  aria-label={t('common.refresh')}
                  data-testid="employees-refresh-btn"
                >
                  <RefreshCw size={14} strokeWidth={1.5} />
                </button>

                <button
                  type="button"
                  className="page-header-btn"
                  onClick={() => setCreating(true)}
                  data-testid="new-employee-btn"
                >
                  <Plus size={14} strokeWidth={1.5} />
                  {t('employees.page.new')}
                </button>
              </>
            }
          />

          {error ? (
            <div
              className="mx-5 mt-3 break-words rounded-[8px] bg-accent-error-10 px-3 py-2 text-[12px] text-accent-error"
              data-testid="employees-error-banner"
            >
              {t('employees.page.loadFailed', { reason: error })}
            </div>
          ) : null}

          <div className="emp-workspace">
            {loading && !employees.length && !error ? (
              <p className="flex items-center gap-2 px-5 py-4 text-[13px] text-text-muted">
                <Loader2 size={14} className="cs-spin" />
                {t('common.loading')}
              </p>
            ) : !employees.length && !error ? (
              <div className="page-scroll">
                <EmptyState
                  Icon={Briefcase}
                  title={t('employees.page.empty')}
                  description={t('employees.page.emptyDesc')}
                />
              </div>
            ) : (
              <EmployeeCardGrid
                employees={employees}
                sessionsByEmployee={sessionsByEmployee}
                queue={modalQueue.queue}
                durationSec={modalQueue.durationSec}
                searchQuery={searchQuery}
                onSearchQueryChange={setSearchQuery}
                statusFilter={statusFilter}
                onStatusFilterChange={setStatusFilter}
                onFocusEmployee={handleFocusEmployee}
                onOpenDetail={(post) => setDetailFor(post)}
                onChangeAvatar={(post) => setAvatarFor(post)}
                onOpenQueueHead={modalQueue.openHead}
                onOpenQueueByEmployee={modalQueue.openByEmployeeId}
                scrollContainerRef={gridScrollRef}
              />
            )}
          </div>
        </>
      )}

      {/* 极简收敛版「新建 Employee 会话」统一宽浮窗 */}
      <LaunchEmployeeDialog
        post={launchFor}
        onClose={() => setLaunchFor(null)}
        onOpenDetail={(post) => setDetailFor(post)}
        onCreated={(launch, text) => {
          launchWorkbenchSession(launch, text);
        }}
      />

      {/* 两栏舒展版「员工详情设置」统一宽浮窗 */}
      <EmployeeDetailDialog
        post={detailFor}
        creating={creating}
        onClose={() => {
          setDetailFor(null);
          setCreating(false);
        }}
        onSaved={reloadAll}
        onChangeAvatar={(post) => setAvatarFor(post)}
        onCreated={(created) => {
          setCreating(false);
          setDetailFor(created);
          setStatusFilter('all');
        }}
      />

      {/* 自定义头像统一宽浮窗 */}
      <EmployeeAvatarModal
        employee={avatarFor}
        onClose={() => setAvatarFor(null)}
        onSaved={() => {
          reloadAll();
        }}
      />

      {/* 多员工交互大浮窗（FIFO 排队 + 2 分钟自减圆环 + 平滑切换动画） */}
      <EmployeeInteractiveModal
        activeItem={modalQueue.activeItem}
        employee={activeModalEmployee}
        queueLength={modalQueue.queue.length}
        decided={modalQueue.decided}
        decisionSummary={modalQueue.decisionSummary}
        decidedAt={modalQueue.decidedAt}
        notice={modalQueue.notice}
        remainingMs={modalQueue.remainingMs}
        durationSec={modalQueue.durationSec}
        transitionPhase={modalQueue.transitionPhase}
        onSubmittingChange={modalQueue.setTimerPaused}
        onGoToSession={handleGoToModalSession}
        onDecided={modalQueue.markDecided}
        onClose={modalQueue.closeModal}
      />

      {/* 超时/关闭收起至胶囊时的非侵入轻提示 */}
      {modalQueue.toast ? (
        <div className="emq-toast" role="status" aria-live="polite" data-testid="emq-toast">
          <Clock size={14} strokeWidth={1.8} style={{ color: 'var(--accent-warning)', flexShrink: 0 }} />
          <span>{modalQueue.toast}</span>
        </div>
      ) : null}
    </div>
  );
}
