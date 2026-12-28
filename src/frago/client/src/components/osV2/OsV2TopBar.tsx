/**
 * OsV2TopBar — Frago OS 2.0 顶部悬浮胶囊栏。
 *
 * 严格落实蓝队 #2 条件：
 * - C-1: 顶栏脉搏明确标注任务粒度（N 任务运转中 · M 项待拍板）；
 * - C-4: L2 员工快切条限制单项 max-width: 132px + title；视口 <=1360px 收敛为 3 位 + `全部 (N) ▾` 可搜索下拉；
 * - P1-6 & P1-8: 全 L1/L2/L3 与全部空间右上角严格统一 `[更多工具]` `[切换 1.0]` `[深浅主题]` `[设置]`。
 */

import { useEffect, useMemo, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { useTranslation } from 'react-i18next';
import {
  ArrowLeft,
  ChevronDown,
  LayoutPanelLeft,
  Moon,
  MoreHorizontal,
  Search,
  Settings,
  Sun,
} from 'lucide-react';
import type { EmployeePost } from '@/hooks/useEmployees';
import EmployeeAvatar from '@/components/employees/EmployeeAvatar';
import type { OsV2NavigationState } from './OsV2SwitchMap';
import { computeQuickSwitcherEmployees } from './osV2Logic';

export interface OsV2TopBarProps {
  nav: OsV2NavigationState;
  sortedEmployees: EmployeePost[];
  activeEmployee: EmployeePost | null;
  activeSessionTitle: string | null;
  activeEmployeeCount?: number;
  runningTaskCount: number;
  pendingDecisionCount: number;
  theme: 'dark' | 'light';
  hasMoreToolsAlert: boolean;
  onToggleTheme: () => void;
  onSwitchToV1: () => void;
  onOpenSettings: () => void;
  onOpenSearch: () => void;
  onOpenDecisionQueue: () => void;
  onBackToL1: () => void;
  onBackToL2: () => void;
  onSelectEmployeeL2: (employeeId: string) => void;
  moreToolsOpen: boolean;
  onToggleMoreTools: (rect: DOMRect) => void;
}

function useNarrowViewport(breakpoint = 1360): boolean {
  const [narrow, setNarrow] = useState(() =>
    typeof window !== 'undefined' ? window.innerWidth <= breakpoint : false
  );
  useEffect(() => {
    if (typeof window === 'undefined') return;
    const onResize = () => setNarrow(window.innerWidth <= breakpoint);
    window.addEventListener('resize', onResize);
    return () => window.removeEventListener('resize', onResize);
  }, [breakpoint]);
  return narrow;
}

export default function OsV2TopBar({
  nav,
  sortedEmployees,
  activeEmployee,
  activeSessionTitle,
  activeEmployeeCount,
  runningTaskCount,
  pendingDecisionCount,
  theme,
  hasMoreToolsAlert,
  onToggleTheme,
  onSwitchToV1,
  onOpenSettings,
  onOpenSearch,
  onOpenDecisionQueue,
  onBackToL1,
  onBackToL2,
  onSelectEmployeeL2,
  moreToolsOpen,
  onToggleMoreTools,
}: OsV2TopBarProps) {
  const { t } = useTranslation();
  const isNarrow = useNarrowViewport(1360);
  const moreBtnRef = useRef<HTMLButtonElement | null>(null);
  const allPickerBtnRef = useRef<HTMLButtonElement | null>(null);
  const allPickerPopRef = useRef<HTMLDivElement | null>(null);

  const [allPickerOpen, setAllPickerOpen] = useState(false);
  const [pickerQuery, setPickerQuery] = useState('');

  useEffect(() => {
    if (!allPickerOpen) return;
    const onMouseDown = (e: MouseEvent) => {
      if (
        allPickerPopRef.current &&
        !allPickerPopRef.current.contains(e.target as Node) &&
        allPickerBtnRef.current &&
        !allPickerBtnRef.current.contains(e.target as Node)
      ) {
        setAllPickerOpen(false);
      }
    };
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape') setAllPickerOpen(false);
    };
    document.addEventListener('mousedown', onMouseDown);
    document.addEventListener('keydown', onKeyDown);
    return () => {
      document.removeEventListener('mousedown', onMouseDown);
      document.removeEventListener('keydown', onKeyDown);
    };
  }, [allPickerOpen]);

  // C-4: <= 1360px 时直显快切收敛至 3 位，其余全部在「全部 (N) ▾」可搜索下拉
  const quickEmployees = useMemo(
    () => computeQuickSwitcherEmployees(sortedEmployees, nav.employeeId, isNarrow ? 3 : 4),
    [sortedEmployees, nav.employeeId, isNarrow]
  );

  const filteredPickerEmployees = useMemo(() => {
    const q = pickerQuery.trim().toLowerCase();
    if (!q) return sortedEmployees;
    return sortedEmployees.filter(
      (e) =>
        e.title.toLowerCase().includes(q) ||
        e.member_post_id.toLowerCase().includes(q) ||
        (e.description || '').toLowerCase().includes(q)
    );
  }, [sortedEmployees, pickerQuery]);

  const spaceLabel = useMemo(() => {
    switch (nav.space) {
      case 'recipes':
        return t('osV2.dock.recipes');
      case 'files_data':
        return t('osV2.dock.filesData');
      case 'todo_schedule':
        return t('osV2.dock.todoSchedule');
      case 'settings':
        return t('osV2.settings');
      case 'desktop':
        return t('osV2.more.desktop');
      case 'vibe_teaming':
        return t('osV2.more.vibeTeaming');
      case 'whisper':
        return t('osV2.more.whisper');
      default:
        return 'Frago OS 2.0';
    }
  }, [nav.space, t]);

  const renderLeftContext = () => {
    if (nav.space === 'employee' && nav.employeeLevel === 'l2') {
      return (
        <>
          <button
            type="button"
            className="v2-pill"
            data-testid="v2-l2-back-btn"
            onClick={onBackToL1}
          >
            <ArrowLeft size={14} strokeWidth={1.7} />
            <span>{t('osV2.l2.allEmployees')}</span>
          </button>

          <div className="v2-quick-switcher" data-testid="v2-l2-quick-switcher">
            {quickEmployees.map((emp) => {
              const isCurrent = emp.member_post_id === nav.employeeId;
              return (
                <button
                  key={emp.member_post_id}
                  type="button"
                  className={`v2-qs-item ${isCurrent ? 'active' : ''}`}
                  data-testid={`v2-qs-item-${emp.member_post_id}`}
                  title={emp.title}
                  onClick={() => onSelectEmployeeL2(emp.member_post_id)}
                >
                  <span className="v2-qs-item-label">{emp.title}</span>
                </button>
              );
            })}

            <button
              ref={allPickerBtnRef}
              type="button"
              className="v2-qs-item v2-qs-all"
              data-testid="v2-qs-all-btn"
              onClick={() => {
                setPickerQuery('');
                setAllPickerOpen((v) => !v);
              }}
            >
              <span>{t('osV2.l2.allPicker', { n: sortedEmployees.length })}</span>
              <ChevronDown size={13} strokeWidth={1.7} />
            </button>
          </div>
        </>
      );
    }

    if (nav.space === 'employee' && nav.employeeLevel === 'l2_independent') {
      return (
        <div className="v2-crumb-bar" data-testid="v2-indep-crumb">
          <button type="button" className="v2-crumb-btn" onClick={onBackToL1}>
            <ArrowLeft size={13} strokeWidth={1.7} />
            <span>{t('osV2.l2.allEmployees')}</span>
          </button>
          <span className="v2-crumb-sep">/</span>
          <span className="v2-crumb-current">{t('osV2.l2.independentTitle')}</span>
        </div>
      );
    }

    if (nav.space === 'employee' && nav.employeeLevel === 'l3') {
      const parentLabel = activeEmployee
        ? activeEmployee.title
        : t('osV2.l3.independentCrumb');
      return (
        <div className="v2-crumb-bar" data-testid="v2-l3-breadcrumb">
          <button
            type="button"
            className="v2-crumb-btn"
            data-testid="v2-l3-crumb-l1"
            onClick={onBackToL1}
          >
            <ArrowLeft size={13} strokeWidth={1.7} />
            <span>{t('osV2.l2.allEmployees')}</span>
          </button>
          <span className="v2-crumb-sep">/</span>
          <button
            type="button"
            className="v2-crumb-btn"
            data-testid="v2-l3-crumb-l2"
            onClick={onBackToL2}
          >
            <span>{parentLabel}</span>
          </button>
          <span className="v2-crumb-sep">/</span>
          <span className="v2-crumb-current" title={activeSessionTitle ?? ''}>
            {activeSessionTitle || nav.sessionId}
          </span>
        </div>
      );
    }

    // L1 或其他空间：品牌脉搏胶囊
    const hasPulseActivity =
      (activeEmployeeCount ?? 0) > 0 || runningTaskCount > 0 || pendingDecisionCount > 0;
    return (
      <div className="v2-pill" style={{ cursor: 'default' }} data-testid="v2-top-pulse">
        <img src="/icons/logo-32.png" alt="" className="v2-brand-logo" />
        <span style={{ fontWeight: 600 }}>{spaceLabel}</span>
        {nav.space === 'employee' ? (
          <>
            <span className="v2-pulse-sep">·</span>
            {hasPulseActivity ? (
              <>
                {typeof activeEmployeeCount === 'number' ? (
                  <>
                    <span className="v2-pulse-link is-stat" style={{ cursor: 'default' }}>
                      <span
                        className={`v2-dot ${activeEmployeeCount > 0 ? 'green' : 'muted'}`}
                      />
                      <span data-testid="v2-pulse-running-employees">
                        {t('osV2.pulse.runningEmployees', { n: activeEmployeeCount })}
                      </span>
                    </span>
                    <span className="v2-pulse-sep">·</span>
                    <span
                      className="v2-pulse-sub"
                      data-testid="v2-pulse-running"
                    >
                      {t('osV2.pulse.activeTasks', { n: runningTaskCount })}
                    </span>
                  </>
                ) : (
                  <span className="v2-pulse-link" style={{ cursor: 'default' }}>
                    <span className={`v2-dot ${runningTaskCount > 0 ? 'green' : 'muted'}`} />
                    <span data-testid="v2-pulse-running">
                      {t('osV2.pulse.runningTasks', { n: runningTaskCount })}
                    </span>
                  </span>
                )}
                {pendingDecisionCount > 0 ? (
                  <button
                    type="button"
                    className="v2-pulse-link is-amber"
                    data-testid="v2-pulse-decision-btn"
                    onClick={onOpenDecisionQueue}
                  >
                    <span className="v2-dot amber" />
                    <span>{t('osV2.pulse.pendingDecisions', { n: pendingDecisionCount })}</span>
                  </button>
                ) : null}
              </>
            ) : (
              <span className="v2-pulse-link" style={{ cursor: 'default' }}>
                <span className="v2-dot muted" />
                <span>{t('osV2.pulse.allCalm')}</span>
              </span>
            )}
          </>
        ) : null}
      </div>
    );
  };

  const pickerAnchorRect = allPickerBtnRef.current?.getBoundingClientRect() ?? null;

  return (
    <header className="v2-topbar" data-testid="v2-topbar">
      <div className="v2-top-left">{renderLeftContext()}</div>

      <div className="v2-top-center">
        <button
          type="button"
          className="v2-pill v2-search-trigger"
          data-testid="v2-search-trigger"
          onClick={onOpenSearch}
        >
          <span style={{ display: 'inline-flex', alignItems: 'center', gap: 7 }}>
            <Search size={14} strokeWidth={1.6} />
            <span>{t('osV2.searchPlaceholder')}</span>
          </span>
          <span className="v2-kbd">⌘K</span>
        </button>
      </div>

      {/* P1-6 & P1-8: 全层级严格统一的右上角工具簇 */}
      <div className="v2-top-right">
        <button
          ref={moreBtnRef}
          type="button"
          className={`v2-pill ${moreToolsOpen ? 'is-active' : ''}`}
          style={{ position: 'relative' }}
          data-testid="v2-more-tools-btn"
          aria-expanded={moreToolsOpen}
          onClick={() => {
            const rect = moreBtnRef.current?.getBoundingClientRect();
            if (rect) onToggleMoreTools(rect);
          }}
        >
          <MoreHorizontal size={15} strokeWidth={1.7} />
          <span>{t('osV2.moreTools')}</span>
          {hasMoreToolsAlert ? <span className="v2-alert-dot" data-testid="v2-more-alert-dot" /> : null}
        </button>

        <button
          type="button"
          className="v2-pill"
          data-testid="switch-to-v1-btn"
          title={t('osV2.switchToV1Tooltip')}
          onClick={onSwitchToV1}
        >
          <LayoutPanelLeft size={14} strokeWidth={1.6} />
          <span>{t('osV2.switchToV1')}</span>
        </button>

        <button
          type="button"
          className="v2-pill v2-pill-icon"
          data-testid="v2-theme-toggle-btn"
          title={theme === 'dark' ? t('osV2.themeToLight') : t('osV2.themeToDark')}
          aria-label={theme === 'dark' ? t('osV2.themeToLight') : t('osV2.themeToDark')}
          onClick={onToggleTheme}
        >
          {theme === 'dark' ? (
            <Sun size={15} strokeWidth={1.6} />
          ) : (
            <Moon size={15} strokeWidth={1.6} />
          )}
        </button>

        <button
          type="button"
          className={`v2-pill ${nav.space === 'settings' ? 'is-active' : ''}`}
          data-testid="v2-settings-btn"
          onClick={onOpenSettings}
        >
          <Settings size={15} strokeWidth={1.6} />
          <span>{t('osV2.settings')}</span>
        </button>
      </div>

      {/* L2 全部员工可搜索下拉 */}
      {allPickerOpen && pickerAnchorRect
        ? createPortal(
            <div
              ref={allPickerPopRef}
              className="v2-popover"
              style={{
                top: pickerAnchorRect.bottom + 8,
                left: Math.max(16, Math.min(pickerAnchorRect.left, window.innerWidth - 320)),
              }}
              data-testid="v2-qs-all-popover"
            >
              <div style={{ padding: '2px 4px 8px' }}>
                <input
                  type="text"
                  value={pickerQuery}
                  onChange={(e) => setPickerQuery(e.target.value)}
                  placeholder={t('osV2.l2.pickerSearch')}
                  data-testid="v2-qs-all-search"
                  autoFocus
                  style={{
                    width: '100%',
                    height: 32,
                    padding: '0 10px',
                    borderRadius: 9,
                    border: '1px solid var(--border-strong)',
                    background: 'var(--bg-secondary)',
                    color: 'var(--text-primary)',
                    fontSize: 12.5,
                    outline: 'none',
                  }}
                />
              </div>
              <div style={{ maxHeight: 320, overflowY: 'auto' }}>
                {filteredPickerEmployees.map((emp) => (
                  <button
                    key={emp.member_post_id}
                    type="button"
                    className="v2-pop-item"
                    onClick={() => {
                      setAllPickerOpen(false);
                      onSelectEmployeeL2(emp.member_post_id);
                    }}
                  >
                    <span className="v2-pop-item-left">
                      <EmployeeAvatar
                        employeeId={emp.member_post_id}
                        avatar={emp.avatar_resolved}
                        size={22}
                        ariaLabel={emp.title}
                      />
                      <span
                        style={{
                          overflow: 'hidden',
                          textOverflow: 'ellipsis',
                          whiteSpace: 'nowrap',
                        }}
                      >
                        {emp.title}
                      </span>
                    </span>
                    {emp.member_post_id === nav.employeeId ? (
                      <span className="v2-dot green" />
                    ) : null}
                  </button>
                ))}
              </div>
            </div>,
            document.body
          )
        : null}
    </header>
  );
}
