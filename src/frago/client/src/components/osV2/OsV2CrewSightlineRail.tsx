/**
 * OsV2CrewSightlineRail — 双形态「班底视野轨 (Crew Sightline Rail)」（模块二）。
 *
 * 严格落实放行单 PM-RELEASE-20261228-OS2-MENU-CREW-L2-1：
 * - 100% 只读投影：仅消费 OsV2Shell 已有内存真源（sortedEmployees / sessionsByEmployee / viewedAtBySessionId），
 *   绝不在前端构建第二业务真源；
 * - 统一 1680px 响应断点（L2 与 L3 完全一致）：≥1680px 为 228px 悬浮磨砂名单轨，<1680px 收敛为 64px 头像微轨，
 *   支持 ◧ 手动展开/收起与本地持久化；
 * - 产品口径严格一致：轨头数字恒等于「待拍板 + 运转中 + 今日交付」三组人数之和；
 * - 原地 100% 不透明实底「工位快览卡 (Crew Peek Card)」通过 createPortal 挂至视口顶层，零透底叠字；
 * - 底部「全部 N 位员工 (⌘J)」可搜速切面板（带实时状态点）+「独立会话」入口，并支持全局 ⌘J / Ctrl+J 唤起。
 */

import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { useTranslation } from 'react-i18next';
import {
  CornerUpLeft,
  MessageSquare,
  PanelLeftClose,
  PanelLeftOpen,
  Search,
  X,
} from 'lucide-react';
import type { EmployeePost } from '@/hooks/useEmployees';
import type { WorkbenchSession } from '@/hooks/useWorkbenchSessions';
import EmployeeAvatar from '@/components/employees/EmployeeAvatar';
import { shortAge } from '@/components/sessionWorkbench/SessionItem';
import {
  classifyEmployeeBucket,
  cleanV2TextTitle,
  formatClockHm,
  getEmployeeActiveSessions,
  getEmployeeActiveTasks,
  getEmployeePendingDecisionCount,
  getEmployeeTodayDeliveredTasks,
  getEmployeeTotalSessions,
  type CrewSightlineEntry,
  type CrewSightlineProjection,
} from './osV2Logic';

export interface OsV2CrewSightlineRailProps {
  projection: CrewSightlineProjection;
  allEmployees: EmployeePost[];
  sessionsByEmployee: Map<string, WorkbenchSession[]>;
  pendingDecisionEmployeeIds: Set<string>;
  viewedAtBySessionId?: Readonly<Record<string, number>>;
  activeEmployeeId: string | null;
  activeEmployeeTitle?: string | null;
  previousEmployee: EmployeePost | null;
  independentCount: number;
  isIndependentView: boolean;
  /** true = 64px 头像微轨；false = 228px 完整名单轨。 */
  compact: boolean;
  /** 当前所在视图层级（l2 单击直接切看板；l3 单击直达优先活跃/待拍板会话或看板）。 */
  mode: 'l2' | 'l3';
  onToggleCompact: () => void;
  onReturnToPrevious: () => void;
  onSelectEmployeeBoard: (employeeId: string) => void;
  onSelectSession: (
    sessionId: string,
    employeeId: string,
    session?: WorkbenchSession | null
  ) => void;
  onOpenIndependent: () => void;
}

interface PeekState {
  employee: EmployeePost;
  anchorTop: number;
  anchorLeft: number;
}

const PEEK_OPEN_DELAY_MS = 120;
const PEEK_CLOSE_DELAY_MS = 180;

export default function OsV2CrewSightlineRail({
  projection,
  allEmployees,
  sessionsByEmployee,
  pendingDecisionEmployeeIds,
  viewedAtBySessionId,
  activeEmployeeId,
  activeEmployeeTitle,
  previousEmployee,
  independentCount,
  isIndependentView,
  compact,
  mode,
  onToggleCompact,
  onReturnToPrevious,
  onSelectEmployeeBoard,
  onSelectSession,
  onOpenIndependent,
}: OsV2CrewSightlineRailProps) {
  const { t } = useTranslation();
  const railRef = useRef<HTMLElement | null>(null);
  const pickerRef = useRef<HTMLDivElement | null>(null);
  const pickerInputRef = useRef<HTMLInputElement | null>(null);
  const openTimerRef = useRef<number | null>(null);
  const closeTimerRef = useRef<number | null>(null);

  const [peek, setPeek] = useState<PeekState | null>(null);
  const [pickerOpen, setPickerOpen] = useState(false);
  const [pickerQuery, setPickerQuery] = useState('');
  const [pickerAnchorRect, setPickerAnchorRect] = useState<DOMRect | null>(null);

  const clearPeekTimers = useCallback(() => {
    if (openTimerRef.current !== null) {
      window.clearTimeout(openTimerRef.current);
      openTimerRef.current = null;
    }
    if (closeTimerRef.current !== null) {
      window.clearTimeout(closeTimerRef.current);
      closeTimerRef.current = null;
    }
  }, []);

  useEffect(() => clearPeekTimers, [clearPeekTimers]);

  // 切走员工或开关全员选择器时关闭工位快览卡
  useEffect(() => {
    setPeek(null);
    clearPeekTimers();
  }, [activeEmployeeId, pickerOpen, clearPeekTimers]);

  const openPicker = useCallback(() => {
    setPeek(null);
    setPickerQuery('');
    const rect = railRef.current?.getBoundingClientRect() ?? null;
    setPickerAnchorRect(rect);
    setPickerOpen(true);
    window.setTimeout(() => pickerInputRef.current?.focus(), 20);
  }, []);

  // 全局 ⌘J / Ctrl+J 唤起全员速切面板，Esc 关闭
  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'j') {
        e.preventDefault();
        if (pickerOpen) setPickerOpen(false);
        else openPicker();
      } else if (e.key === 'Escape') {
        if (pickerOpen) setPickerOpen(false);
        if (peek) setPeek(null);
      }
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [pickerOpen, peek, openPicker]);

  useEffect(() => {
    if (!pickerOpen) return;
    const onMouseDown = (e: MouseEvent) => {
      if (
        pickerRef.current &&
        !pickerRef.current.contains(e.target as Node) &&
        railRef.current &&
        !railRef.current.contains(e.target as Node)
      ) {
        setPickerOpen(false);
      }
    };
    document.addEventListener('mousedown', onMouseDown);
    return () => document.removeEventListener('mousedown', onMouseDown);
  }, [pickerOpen]);

  const scheduleOpenPeek = useCallback(
    (emp: EmployeePost, rowEl: HTMLElement | null) => {
      if (pickerOpen || emp.member_post_id === activeEmployeeId) return;
      clearPeekTimers();
      const railRect = railRef.current?.getBoundingClientRect();
      const rowRect = rowEl?.getBoundingClientRect();
      const anchorLeft = (railRect?.right ?? 252) + 12;
      const rawTop = rowRect ? rowRect.top - 12 : (railRect?.top ?? 80) + 64;
      const maxTop = typeof window !== 'undefined' ? Math.max(72, window.innerHeight - 380) : 400;
      const anchorTop = Math.max(70, Math.min(rawTop, maxTop));

      openTimerRef.current = window.setTimeout(() => {
        openTimerRef.current = null;
        setPeek({ employee: emp, anchorLeft, anchorTop });
      }, PEEK_OPEN_DELAY_MS);
    },
    [pickerOpen, activeEmployeeId, clearPeekTimers]
  );

  const scheduleClosePeek = useCallback(() => {
    clearPeekTimers();
    closeTimerRef.current = window.setTimeout(() => {
      closeTimerRef.current = null;
      setPeek(null);
    }, PEEK_CLOSE_DELAY_MS);
  }, [clearPeekTimers]);

  const cancelClosePeek = useCallback(() => {
    if (closeTimerRef.current !== null) {
      window.clearTimeout(closeTimerRef.current);
      closeTimerRef.current = null;
    }
  }, []);

  // 判断当前查看员工是否已出现在三大信号组内
  const signalEmployeeIds = useMemo(() => {
    const set = new Set<string>();
    for (const e of projection.awaiting) set.add(e.employee.member_post_id);
    for (const e of projection.running) set.add(e.employee.member_post_id);
    for (const e of projection.todayDelivered) set.add(e.employee.member_post_id);
    return set;
  }, [projection]);

  const currentNonSignalEmployee = useMemo(() => {
    if (!activeEmployeeId || signalEmployeeIds.has(activeEmployeeId)) return null;
    return allEmployees.find((e) => e.member_post_id === activeEmployeeId) ?? null;
  }, [activeEmployeeId, signalEmployeeIds, allEmployees]);

  // 合并微轨平铺清单（保持 待拍板 -> 运转中 -> 今日交付 顺序；当前非信号员工放首位防迷路）
  const flatSignalEntries = useMemo<CrewSightlineEntry[]>(
    () => [...projection.awaiting, ...projection.running, ...projection.todayDelivered],
    [projection]
  );

  const handleRowClick = useCallback(
    (entry: CrewSightlineEntry) => {
      setPeek(null);
      clearPeekTimers();
      const empId = entry.employee.member_post_id;
      if (mode === 'l3' && empId !== activeEmployeeId && entry.primarySessionId) {
        onSelectSession(entry.primarySessionId, empId, entry.primarySession);
        return;
      }
      onSelectEmployeeBoard(empId);
    },
    [mode, activeEmployeeId, clearPeekTimers, onSelectSession, onSelectEmployeeBoard]
  );

  // 工位快览卡派生实时投影数据（100% 复用已有内存真源）
  const peekData = useMemo(() => {
    if (!peek) return null;
    const emp = peek.employee;
    const empSessions = sessionsByEmployee.get(emp.member_post_id) ?? [];
    const activeTasks = getEmployeeActiveTasks(emp, empSessions);
    const decisionTasks = activeTasks.filter((t) => t.need_decision);
    const runningTasks = activeTasks.filter((t) => !t.need_decision);
    const todayTasks = getEmployeeTodayDeliveredTasks(
      emp,
      empSessions,
      viewedAtBySessionId
    );
    const pendingCount = getEmployeePendingDecisionCount(
      emp,
      empSessions,
      pendingDecisionEmployeeIds
    );
    const activeCount = getEmployeeActiveSessions(emp, empSessions);
    const totalSessions = getEmployeeTotalSessions(emp, empSessions);
    const sessionById = new Map<string, WorkbenchSession>();
    for (const s of empSessions) sessionById.set(s.session_id, s);

    return {
      emp,
      decisionTasks,
      runningTasks,
      todayTasks,
      pendingCount,
      activeCount,
      totalSessions,
      sessionById,
    };
  }, [peek, sessionsByEmployee, pendingDecisionEmployeeIds, viewedAtBySessionId]);

  const filteredAllEmployees = useMemo(() => {
    const q = pickerQuery.trim().toLowerCase();
    if (!q) return allEmployees;
    return allEmployees.filter(
      (e) =>
        e.title.toLowerCase().includes(q) ||
        e.member_post_id.toLowerCase().includes(q) ||
        (e.description || '').toLowerCase().includes(q)
    );
  }, [allEmployees, pickerQuery]);

  const renderWideEntryRow = (entry: CrewSightlineEntry) => {
    const emp = entry.employee;
    const isActive = emp.member_post_id === activeEmployeeId;
    const isPeeking = peek?.employee.member_post_id === emp.member_post_id;
    const pipClass =
      entry.group === 'decision'
        ? 'is-amber'
        : entry.group === 'running'
          ? 'is-green'
          : 'is-receipt';

    return (
      <button
        key={emp.member_post_id}
        type="button"
        className={`v2-crew-row${isActive ? ' is-active' : ''}${
          isActive && entry.group === 'decision' ? ' is-amber-active' : ''
        }${isPeeking ? ' is-peeking' : ''}`}
        data-testid={`v2-crew-row-${emp.member_post_id}`}
        data-crew-group={entry.group}
        onClick={() => handleRowClick(entry)}
        onMouseEnter={(e) => scheduleOpenPeek(emp, e.currentTarget)}
        onMouseLeave={scheduleClosePeek}
        onFocus={(e) => scheduleOpenPeek(emp, e.currentTarget)}
        onBlur={scheduleClosePeek}
      >
        <div className="v2-crew-av-box">
          <div className="v2-crew-av">
            <EmployeeAvatar
              employeeId={emp.member_post_id}
              avatar={emp.avatar_resolved}
              size={32}
              ariaLabel={emp.title}
            />
          </div>
          {entry.group !== 'today' || entry.unreadTodayCount > 0 ? (
            <span className={`v2-crew-av-pip ${pipClass}`} aria-hidden="true" />
          ) : null}
        </div>

        <div className="v2-crew-meta">
          <div className="v2-crew-top">
            <span className="v2-crew-name" title={emp.title}>
              {emp.title}
            </span>
            {isActive ? (
              <span
                className={`v2-crew-num ${
                  entry.group === 'decision' ? 'is-cur-amber' : 'is-cur'
                }`}
              >
                {t('osV2.crew.currentTag')}
              </span>
            ) : entry.group === 'decision' ? (
              <span className="v2-crew-num is-amber">
                {Math.max(1, entry.pendingDecisionCount)}
              </span>
            ) : entry.group === 'running' ? (
              <span className="v2-crew-num is-green">
                {Math.max(1, entry.activeTaskCount)}
              </span>
            ) : (
              <span className="v2-crew-num is-time">{formatClockHm(entry.latestTs)}</span>
            )}
          </div>
          {entry.subtitle ? (
            <div className="v2-crew-sub" title={entry.subtitle}>
              {entry.subtitle}
            </div>
          ) : null}
        </div>
      </button>
    );
  };

  return (
    <aside
      ref={railRef}
      className={`v2-crew-rail${compact ? ' is-mini' : ''}`}
      data-testid="v2-crew-rail"
      data-rail-mode={compact ? 'compact' : 'wide'}
      aria-label={t('osV2.crew.title')}
    >
      {compact ? (
        /* ==================== 64px 头像微轨形态 ==================== */
        <div className="v2-crew-mini-col" data-testid="v2-crew-mini-view">
          <button
            type="button"
            className="v2-crew-icon-btn"
            data-testid="v2-crew-toggle-btn"
            title={t('osV2.crew.expandRail')}
            aria-label={t('osV2.crew.expandRail')}
            onClick={onToggleCompact}
          >
            <PanelLeftOpen size={15} strokeWidth={1.7} />
          </button>

          {previousEmployee ? (
            <button
              type="button"
              className="v2-crew-mini-ret"
              data-testid="v2-crew-mini-return"
              title={t('osV2.topReturnTooltip', { name: previousEmployee.title })}
              aria-label={t('osV2.topReturnTooltip', { name: previousEmployee.title })}
              onClick={onReturnToPrevious}
            >
              <div className="v2-crew-mini-av">
                <EmployeeAvatar
                  employeeId={previousEmployee.member_post_id}
                  avatar={previousEmployee.avatar_resolved}
                  size={28}
                  ariaLabel={previousEmployee.title}
                />
              </div>
              <span className="v2-crew-mini-ret-ico" aria-hidden="true">
                <CornerUpLeft size={9} strokeWidth={2.2} />
              </span>
            </button>
          ) : null}

          <div className="v2-crew-mini-div" />

          <div className="v2-crew-mini-list">
            {currentNonSignalEmployee ? (
              <button
                type="button"
                className="v2-crew-mini-av-btn is-active"
                data-testid={`v2-crew-mini-emp-${currentNonSignalEmployee.member_post_id}`}
                title={currentNonSignalEmployee.title}
                aria-label={currentNonSignalEmployee.title}
                onClick={() => onSelectEmployeeBoard(currentNonSignalEmployee.member_post_id)}
              >
                <div className="v2-crew-mini-av">
                  <EmployeeAvatar
                    employeeId={currentNonSignalEmployee.member_post_id}
                    avatar={currentNonSignalEmployee.avatar_resolved}
                    size={32}
                    ariaLabel={currentNonSignalEmployee.title}
                  />
                </div>
              </button>
            ) : null}

            {flatSignalEntries.map((entry) => {
              const emp = entry.employee;
              const isActive = emp.member_post_id === activeEmployeeId;
              const isPeeking = peek?.employee.member_post_id === emp.member_post_id;
              return (
                <button
                  key={emp.member_post_id}
                  type="button"
                  className={`v2-crew-mini-av-btn${isActive ? ' is-active' : ''}${
                    isPeeking ? ' is-peeking' : ''
                  }`}
                  data-testid={`v2-crew-mini-emp-${emp.member_post_id}`}
                  title={emp.title}
                  aria-label={emp.title}
                  onClick={() => handleRowClick(entry)}
                  onMouseEnter={(e) => scheduleOpenPeek(emp, e.currentTarget)}
                  onMouseLeave={scheduleClosePeek}
                  onFocus={(e) => scheduleOpenPeek(emp, e.currentTarget)}
                  onBlur={scheduleClosePeek}
                >
                  <div className="v2-crew-mini-av">
                    <EmployeeAvatar
                      employeeId={emp.member_post_id}
                      avatar={emp.avatar_resolved}
                      size={32}
                      ariaLabel={emp.title}
                    />
                  </div>
                  {entry.group === 'decision' ? (
                    <span className="v2-crew-mini-badge is-amber">
                      {Math.max(1, entry.pendingDecisionCount)}
                    </span>
                  ) : entry.group === 'running' ? (
                    <span className="v2-crew-mini-badge is-green" />
                  ) : entry.unreadTodayCount > 0 ? (
                    <span className="v2-crew-mini-badge is-receipt" />
                  ) : null}
                </button>
              );
            })}
          </div>

          <div className="v2-crew-mini-ft">
            <button
              type="button"
              className="v2-crew-mini-all"
              data-testid="v2-crew-all-btn"
              title={t('osV2.crew.searchAllBtn', { n: allEmployees.length })}
              aria-label={t('osV2.crew.searchAllBtn', { n: allEmployees.length })}
              onClick={openPicker}
            >
              <Search size={12.5} strokeWidth={1.7} />
              <span>{allEmployees.length}</span>
            </button>
          </div>
        </div>
      ) : (
        /* ==================== 228px 完整班底名单轨 ==================== */
        <>
          <div className="v2-crew-hd">
            <div className="v2-crew-title">
              <span>{t('osV2.crew.title')}</span>
              <span className="v2-crew-cnt" data-testid="v2-crew-signal-count">
                {projection.totalSignalCount}
              </span>
            </div>
            <div className="v2-crew-hd-acts">
              <button
                type="button"
                className="v2-crew-icon-btn"
                title={t('osV2.crew.searchAllShort')}
                aria-label={t('osV2.crew.searchAllShort')}
                onClick={openPicker}
              >
                <Search size={13.5} strokeWidth={1.7} />
              </button>
              <button
                type="button"
                className="v2-crew-icon-btn"
                data-testid="v2-crew-toggle-btn"
                title={t('osV2.crew.collapseRail')}
                aria-label={t('osV2.crew.collapseRail')}
                onClick={onToggleCompact}
              >
                <PanelLeftClose size={14} strokeWidth={1.7} />
              </button>
            </div>
          </div>

          <div className="v2-crew-scroll">
            {previousEmployee ? (
              <button
                type="button"
                className="v2-crew-return"
                data-testid="v2-crew-rail-return"
                onClick={onReturnToPrevious}
              >
                <CornerUpLeft size={13} strokeWidth={1.8} style={{ flexShrink: 0 }} />
                <div className="v2-crew-return-txt">
                  <span className="v2-crew-return-k">{t('osV2.crew.justViewed')}</span>
                  <span className="v2-crew-return-v">{previousEmployee.title}</span>
                </div>
              </button>
            ) : null}

            {currentNonSignalEmployee ? (
              <div className="v2-crew-grp" data-testid="v2-crew-group-current">
                <div className="v2-crew-grp-hd">
                  <span className="v2-crew-grp-l">
                    <span className="v2-dot muted" />
                    <span>{t('osV2.crew.groupCurrent')}</span>
                  </span>
                </div>
                <button
                  type="button"
                  className="v2-crew-row is-active"
                  data-testid={`v2-crew-row-${currentNonSignalEmployee.member_post_id}`}
                  onClick={() => onSelectEmployeeBoard(currentNonSignalEmployee.member_post_id)}
                >
                  <div className="v2-crew-av-box">
                    <div className="v2-crew-av">
                      <EmployeeAvatar
                        employeeId={currentNonSignalEmployee.member_post_id}
                        avatar={currentNonSignalEmployee.avatar_resolved}
                        size={32}
                        ariaLabel={currentNonSignalEmployee.title}
                      />
                    </div>
                  </div>
                  <div className="v2-crew-meta">
                    <div className="v2-crew-top">
                      <span className="v2-crew-name">{currentNonSignalEmployee.title}</span>
                      <span className="v2-crew-num is-cur">{t('osV2.crew.currentTag')}</span>
                    </div>
                    {currentNonSignalEmployee.description ? (
                      <div className="v2-crew-sub">{currentNonSignalEmployee.description}</div>
                    ) : null}
                  </div>
                </button>
              </div>
            ) : null}

            {projection.awaiting.length > 0 ? (
              <div className="v2-crew-grp" data-testid="v2-crew-group-decision">
                <div className="v2-crew-grp-hd">
                  <span className="v2-crew-grp-l">
                    <span className="v2-dot amber" />
                    <span>{t('osV2.crew.groupDecision')}</span>
                  </span>
                  <span className="v2-crew-grp-cnt" data-testid="v2-crew-count-decision">
                    {projection.awaiting.length}
                  </span>
                </div>
                {projection.awaiting.map(renderWideEntryRow)}
              </div>
            ) : null}

            {projection.running.length > 0 ? (
              <div className="v2-crew-grp" data-testid="v2-crew-group-running">
                <div className="v2-crew-grp-hd">
                  <span className="v2-crew-grp-l">
                    <span className="v2-dot green" />
                    <span>{t('osV2.crew.groupRunning')}</span>
                  </span>
                  <span className="v2-crew-grp-cnt" data-testid="v2-crew-count-running">
                    {projection.running.length}
                  </span>
                </div>
                {projection.running.map(renderWideEntryRow)}
              </div>
            ) : null}

            {projection.todayDelivered.length > 0 ? (
              <div className="v2-crew-grp" data-testid="v2-crew-group-today">
                <div className="v2-crew-grp-hd">
                  <span className="v2-crew-grp-l">
                    <span className="v2-dot receipt" />
                    <span>{t('osV2.crew.groupToday')}</span>
                  </span>
                  <span className="v2-crew-grp-cnt" data-testid="v2-crew-count-today">
                    {projection.todayDelivered.length}
                  </span>
                </div>
                {projection.todayDelivered.map(renderWideEntryRow)}
              </div>
            ) : null}

            {projection.totalSignalCount === 0 && !currentNonSignalEmployee ? (
              <div className="v2-crew-empty">{t('osV2.crew.emptySignals')}</div>
            ) : null}
          </div>

          <div className="v2-crew-ft">
            <button
              type="button"
              className="v2-crew-all-btn"
              data-testid="v2-crew-all-btn"
              onClick={openPicker}
            >
              <span style={{ display: 'inline-flex', alignItems: 'center', gap: 6 }}>
                <Search size={12.5} strokeWidth={1.7} />
                <span>{t('osV2.crew.searchAllBtn', { n: allEmployees.length })}</span>
              </span>
              <span className="v2-kbd">⌘J</span>
            </button>

            <button
              type="button"
              className={`v2-crew-indep-link${isIndependentView ? ' is-active' : ''}`}
              data-testid="v2-crew-indep-btn"
              onClick={onOpenIndependent}
            >
              <span style={{ display: 'inline-flex', alignItems: 'center', gap: 6 }}>
                <MessageSquare size={12.5} strokeWidth={1.6} />
                <span>{t('osV2.crew.independentLink')}</span>
              </span>
              <span className="v2-crew-cnt">{independentCount}</span>
            </button>
          </div>
        </>
      )}

      {/* ==================== 100% 不透明实底「工位快览卡」Portal ==================== */}
      {peek && peekData
        ? createPortal(
            <div
              className={`v2-crew-peek${peekData.pendingCount > 0 ? ' is-decision' : ''}`}
              style={{ top: peek.anchorTop, left: peek.anchorLeft }}
              data-testid="v2-crew-peek-card"
              data-peek-employee={peekData.emp.member_post_id}
              onMouseEnter={cancelClosePeek}
              onMouseLeave={scheduleClosePeek}
            >
              <div className="v2-crew-peek-hd">
                <div className="v2-crew-peek-id">
                  <div
                    className={`v2-crew-peek-av${
                      peekData.pendingCount > 0
                        ? ' is-amber'
                        : peekData.activeCount > 0
                          ? ' is-green'
                          : ''
                    }`}
                  >
                    <EmployeeAvatar
                      employeeId={peekData.emp.member_post_id}
                      avatar={peekData.emp.avatar_resolved}
                      size={32}
                      ariaLabel={peekData.emp.title}
                    />
                  </div>
                  <div style={{ minWidth: 0 }}>
                    <div className="v2-crew-peek-name">{peekData.emp.title}</div>
                    <div className="v2-crew-peek-stat">
                      {peekData.pendingCount > 0 ? (
                        <>
                          <span className="v2-dot amber" />
                          <span>{t('osV2.crew.peekDecisionStat', { n: peekData.pendingCount })}</span>
                          <span>·</span>
                        </>
                      ) : peekData.activeCount > 0 ? (
                        <>
                          <span className="v2-dot green" />
                          <span>{t('osV2.crew.peekRunningStat', { n: peekData.activeCount })}</span>
                          <span>·</span>
                        </>
                      ) : peekData.todayTasks.length > 0 ? (
                        <>
                          <span className="v2-dot receipt" />
                          <span>{t('osV2.crew.peekTodayStat', { n: peekData.todayTasks.length })}</span>
                          <span>·</span>
                        </>
                      ) : null}
                      <span>{t('osV2.crew.peekTotalStat', { total: peekData.totalSessions })}</span>
                    </div>
                  </div>
                </div>

                <button
                  type="button"
                  className="v2-crew-peek-board-btn"
                  data-testid="v2-crew-peek-board-btn"
                  onClick={() => {
                    const targetId = peekData.emp.member_post_id;
                    setPeek(null);
                    onSelectEmployeeBoard(targetId);
                  }}
                >
                  {t('osV2.crew.peekOpenBoard')}
                </button>
              </div>

              <div className="v2-crew-peek-body">
                {peekData.decisionTasks.length > 0 ? (
                  <>
                    <div className="v2-crew-peek-sec">
                      <span>{t('osV2.crew.peekDecisionSec')}</span>
                      <span>
                        {peekData.decisionTasks[0].last_active_at
                          ? shortAge(peekData.decisionTasks[0].last_active_at)
                          : ''}
                      </span>
                    </div>
                    {peekData.decisionTasks.slice(0, 2).map((task) => {
                      const title = cleanV2TextTitle(task.title, task.session_id);
                      return (
                        <button
                          key={task.session_id}
                          type="button"
                          className="v2-crew-peek-task is-decision"
                          data-testid={`v2-crew-peek-task-${task.session_id}`}
                          onClick={() => {
                            const empId = peekData.emp.member_post_id;
                            const snap = peekData.sessionById.get(task.session_id) ?? null;
                            setPeek(null);
                            onSelectSession(task.session_id, empId, snap);
                          }}
                        >
                          <div className="v2-crew-peek-task-top">
                            <span className="v2-crew-peek-task-t">
                              <span className="v2-dot amber" style={{ marginRight: 6 }} />
                              {title}
                            </span>
                            <span className="v2-crew-peek-cta">{t('osV2.crew.peekEnterSession')}</span>
                          </div>
                          <div className="v2-crew-peek-task-meta">
                            <span>
                              {task.work_source && task.work_source !== 'human' && task.work_source_label
                                ? task.work_source_label
                                : t('osV2.l2.colDecision')}
                            </span>
                            <span>{t('osV2.crew.peekDirectHint')}</span>
                          </div>
                        </button>
                      );
                    })}
                  </>
                ) : null}

                {peekData.runningTasks.length > 0 ? (
                  <>
                    <div className="v2-crew-peek-sec">
                      <span>{t('osV2.crew.peekRunningSec')}</span>
                      <span>
                        {peekData.runningTasks[0].last_active_at
                          ? shortAge(peekData.runningTasks[0].last_active_at)
                          : ''}
                      </span>
                    </div>
                    {peekData.runningTasks.slice(0, 2).map((task) => {
                      const title = cleanV2TextTitle(task.title, task.session_id);
                      return (
                        <button
                          key={task.session_id}
                          type="button"
                          className="v2-crew-peek-task is-running"
                          data-testid={`v2-crew-peek-task-${task.session_id}`}
                          onClick={() => {
                            const empId = peekData.emp.member_post_id;
                            const snap = peekData.sessionById.get(task.session_id) ?? null;
                            setPeek(null);
                            onSelectSession(task.session_id, empId, snap);
                          }}
                        >
                          <div className="v2-crew-peek-task-top">
                            <span className="v2-crew-peek-task-t">
                              <span className="v2-dot green" style={{ marginRight: 6 }} />
                              {title}
                            </span>
                            <span className="v2-crew-peek-cta is-green">
                              {t('osV2.crew.peekEnterSession')}
                            </span>
                          </div>
                        </button>
                      );
                    })}
                  </>
                ) : null}

                {peekData.todayTasks.length > 0 ? (
                  <>
                    <div className="v2-crew-peek-sec">
                      <span>{t('osV2.crew.peekTodaySec', { n: peekData.todayTasks.length })}</span>
                      <span>{t('osV2.crew.peekTimeOrder')}</span>
                    </div>
                    <div className="v2-crew-peek-list">
                      {peekData.todayTasks.slice(0, 5).map((item) => (
                        <button
                          key={item.session_id}
                          type="button"
                          className="v2-crew-peek-mini-row"
                          data-testid={`v2-crew-peek-today-${item.session_id}`}
                          onClick={() => {
                            const empId = peekData.emp.member_post_id;
                            setPeek(null);
                            onSelectSession(item.session_id, empId, item.session);
                          }}
                        >
                          <span className="v2-crew-peek-mini-l">
                            <span
                              className={`v2-today-dot${item.unread ? ' is-unread' : ''}`}
                              aria-hidden="true"
                            />
                            <span className="v2-crew-peek-mini-t">{item.title}</span>
                          </span>
                          <span className="v2-crew-peek-mini-time">
                            {formatClockHm(item.deliveryTs)}
                          </span>
                        </button>
                      ))}
                    </div>
                  </>
                ) : null}

                {peekData.decisionTasks.length === 0 &&
                peekData.runningTasks.length === 0 &&
                peekData.todayTasks.length === 0 ? (
                  <div className="v2-crew-peek-empty">{t('osV2.crew.peekNoActive')}</div>
                ) : null}
              </div>

              {activeEmployeeTitle ? (
                <div className="v2-crew-peek-ft">
                  <CornerUpLeft size={11.5} strokeWidth={1.8} />
                  <span>{t('osV2.crew.peekReturnGuarantee')}</span>
                  <strong>{t('osV2.crew.peekReturnTo', { name: activeEmployeeTitle })}</strong>
                </div>
              ) : null}
            </div>,
            document.body
          )
        : null}

      {/* ==================== 全部员工 ⌘J 实底可搜索速切面板 Portal ==================== */}
      {pickerOpen
        ? createPortal(
            <div
              ref={pickerRef}
              className="v2-crew-picker"
              style={{
                left: Math.min(
                  (pickerAnchorRect?.right ?? 252) + 12,
                  typeof window !== 'undefined' ? Math.max(16, window.innerWidth - 332) : 260
                ),
                bottom: 78,
              }}
              data-testid="v2-crew-all-picker"
              role="dialog"
              aria-label={t('osV2.crew.searchAllBtn', { n: allEmployees.length })}
            >
              <div className="v2-crew-picker-hd">
                <Search size={13.5} strokeWidth={1.7} style={{ color: 'var(--text-muted)', flexShrink: 0 }} />
                <input
                  ref={pickerInputRef}
                  type="text"
                  className="v2-crew-picker-inp"
                  value={pickerQuery}
                  onChange={(e) => setPickerQuery(e.target.value)}
                  placeholder={t('osV2.crew.pickerPlaceholder')}
                  data-testid="v2-crew-picker-search"
                />
                <button
                  type="button"
                  className="v2-crew-icon-btn"
                  aria-label={t('common.close')}
                  onClick={() => setPickerOpen(false)}
                >
                  <X size={13} strokeWidth={1.8} />
                </button>
              </div>
              <div className="v2-crew-picker-list">
                {filteredAllEmployees.length === 0 ? (
                  <div className="v2-crew-empty">{t('osV2.crew.pickerEmpty')}</div>
                ) : (
                  filteredAllEmployees.map((emp) => {
                    const empSessions = sessionsByEmployee.get(emp.member_post_id) ?? [];
                    const bucket = classifyEmployeeBucket(
                      emp,
                      empSessions,
                      pendingDecisionEmployeeIds
                    );
                    const isCur = emp.member_post_id === activeEmployeeId;
                    const pendingCnt = getEmployeePendingDecisionCount(
                      emp,
                      empSessions,
                      pendingDecisionEmployeeIds
                    );
                    const activeCnt = getEmployeeActiveSessions(emp, empSessions);
                    const todayCnt = getEmployeeTodayDeliveredTasks(
                      emp,
                      empSessions,
                      viewedAtBySessionId
                    ).length;

                    return (
                      <button
                        key={emp.member_post_id}
                        type="button"
                        className={`v2-crew-picker-item${isCur ? ' is-active' : ''}`}
                        data-testid={`v2-crew-picker-item-${emp.member_post_id}`}
                        onClick={() => {
                          setPickerOpen(false);
                          onSelectEmployeeBoard(emp.member_post_id);
                        }}
                      >
                        <span className="v2-crew-picker-item-l">
                          <EmployeeAvatar
                            employeeId={emp.member_post_id}
                            avatar={emp.avatar_resolved}
                            size={24}
                            ariaLabel={emp.title}
                          />
                          <span className="v2-crew-picker-item-name">{emp.title}</span>
                        </span>
                        <span className="v2-crew-picker-item-r">
                          {bucket === 'decision' ? (
                            <span className="v2-crew-num is-amber">{Math.max(1, pendingCnt)}</span>
                          ) : bucket === 'running' ? (
                            <span className="v2-crew-num is-green">{Math.max(1, activeCnt)}</span>
                          ) : bucket === 'today' ? (
                            <span className="v2-dot receipt" />
                          ) : null}
                          {bucket === 'today' && todayCnt > 0 ? (
                            <span className="v2-crew-cnt">{todayCnt}</span>
                          ) : null}
                        </span>
                      </button>
                    );
                  })
                )}
              </div>
            </div>,
            document.body
          )
        : null}
    </aside>
  );
}
