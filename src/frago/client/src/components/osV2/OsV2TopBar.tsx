/**
 * OsV2TopBar — Frago OS 2.0 顶部悬浮胶囊栏（PM-RELEASE-20261228-OS2-MENU-CREW-L2-1）。
 *
 * 严格落实「三档图标认知标尺」与跨员工操作视野规范：
 * - 第一档全球通识纯图标强制去字（配语义 title + aria-label）：`···`（含橙告警点）、`☀/☾`、`⚙`、L2/L3 左上 `←`；
 * - 第二档图标 + 极短锚词：`◫ 1.0`、全局搜索 `搜索… ⌘K`；
 * - L2/L3 顶栏左统一为 `←` + `[头像 · 当前员工名 · 状态/看板]`，彻底删除 L2 旧截断快切胶囊与 `All (N) ▾`，
 *   彻底删除 L3 面包屑末段与主卡抬头重复的会话标题；
 * - 当左班底视野轨处于 64px 头像微轨态且存在上一位看过员工时，顶栏左自动补显 `↩ 返回 <上一员工>` 胶囊；
 *   宽屏 228px 全展轨态下自动隐藏该胶囊，避免与轨顶回程锚重复。
 */

import { useMemo, useRef } from 'react';
import { useTranslation } from 'react-i18next';
import {
  ArrowLeft,
  CornerUpLeft,
  LayoutPanelLeft,
  MessageSquare,
  Moon,
  MoreHorizontal,
  Search,
  Settings,
  Sun,
} from 'lucide-react';
import type { EmployeePost } from '@/hooks/useEmployees';
import EmployeeAvatar from '@/components/employees/EmployeeAvatar';
import type { OsV2NavigationState } from './OsV2SwitchMap';

export interface OsV2TopBarProps {
  nav: OsV2NavigationState;
  activeEmployee: EmployeePost | null;
  /** 当前员工在顶栏左徽标里的实时状态点色（amber / green / receipt / null）。 */
  activeEmployeeDot?: 'amber' | 'green' | 'receipt' | null;
  /** 最近看过、可一键无损回切的上一位员工（不含当前正在看的员工）。 */
  previousEmployee?: EmployeePost | null;
  /** 左侧班底视野轨当前是否为紧凑微轨态（true 时顶栏自动补显 `↩ 返回 <上一员工>`）。 */
  showTopReturnChip?: boolean;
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
  onReturnToPreviousEmployee?: () => void;
  moreToolsOpen: boolean;
  onToggleMoreTools: (rect: DOMRect) => void;
}

export default function OsV2TopBar({
  nav,
  activeEmployee,
  activeEmployeeDot = null,
  previousEmployee = null,
  showTopReturnChip = false,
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
  onReturnToPreviousEmployee,
  moreToolsOpen,
  onToggleMoreTools,
}: OsV2TopBarProps) {
  const { t } = useTranslation();
  const moreBtnRef = useRef<HTMLButtonElement | null>(null);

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
        return t('osV2.brandShort');
    }
  }, [nav.space, t]);

  const renderTopReturnChip = () => {
    if (!showTopReturnChip || !previousEmployee || !onReturnToPreviousEmployee) {
      return null;
    }
    return (
      <button
        type="button"
        className="v2-top-return-chip"
        data-testid="v2-top-return-btn"
        title={t('osV2.topReturnTooltip', { name: previousEmployee.title })}
        onClick={onReturnToPreviousEmployee}
      >
        <CornerUpLeft size={12.5} strokeWidth={1.8} aria-hidden="true" />
        <span className="v2-top-return-av">
          <EmployeeAvatar
            employeeId={previousEmployee.member_post_id}
            avatar={previousEmployee.avatar_resolved}
            size={18}
            ariaLabel={previousEmployee.title}
          />
        </span>
        <span className="v2-top-return-label">
          {t('osV2.topReturnTo', { name: previousEmployee.title })}
        </span>
      </button>
    );
  };

  const renderLeftContext = () => {
    if (nav.space === 'employee' && nav.employeeLevel === 'l2') {
      return (
        <>
          <button
            type="button"
            className="v2-pill v2-pill-icon"
            data-testid="v2-l2-back-btn"
            title={t('osV2.backToHall')}
            aria-label={t('osV2.backToHall')}
            onClick={onBackToL1}
          >
            <ArrowLeft size={15} strokeWidth={1.8} />
          </button>

          {activeEmployee ? (
            <div
              className="v2-emp-crumb is-static"
              data-testid="v2-l2-employee-crumb"
              title={activeEmployee.title}
            >
              <span className="v2-emp-crumb-av">
                <EmployeeAvatar
                  employeeId={activeEmployee.member_post_id}
                  avatar={activeEmployee.avatar_resolved}
                  size={22}
                  ariaLabel={activeEmployee.title}
                />
              </span>
              <span className="v2-emp-crumb-name">{activeEmployee.title}</span>
              {activeEmployeeDot ? (
                <span className={`v2-dot ${activeEmployeeDot}`} aria-hidden="true" />
              ) : null}
            </div>
          ) : null}

          {renderTopReturnChip()}
        </>
      );
    }

    if (nav.space === 'employee' && nav.employeeLevel === 'l2_independent') {
      return (
        <>
          <button
            type="button"
            className="v2-pill v2-pill-icon"
            data-testid="v2-l2-back-btn"
            title={t('osV2.backToHall')}
            aria-label={t('osV2.backToHall')}
            onClick={onBackToL1}
          >
            <ArrowLeft size={15} strokeWidth={1.8} />
          </button>
          <div className="v2-emp-crumb is-static" data-testid="v2-indep-crumb">
            <MessageSquare size={14} strokeWidth={1.7} />
            <span className="v2-emp-crumb-name">{t('osV2.l2.independentTitle')}</span>
          </div>
          {renderTopReturnChip()}
        </>
      );
    }

    if (nav.space === 'employee' && nav.employeeLevel === 'l3') {
      return (
        <>
          <button
            type="button"
            className="v2-pill v2-pill-icon"
            data-testid="v2-l3-crumb-l1"
            title={t('osV2.backToHall')}
            aria-label={t('osV2.backToHall')}
            onClick={onBackToL1}
          >
            <ArrowLeft size={15} strokeWidth={1.8} />
          </button>

          <button
            type="button"
            className="v2-emp-crumb"
            data-testid="v2-l3-crumb-l2"
            title={
              activeEmployee
                ? `${activeEmployee.title} · ${t('osV2.backToBoard')}`
                : t('osV2.l3.independentCrumb')
            }
            onClick={onBackToL2}
          >
            {activeEmployee ? (
              <span className="v2-emp-crumb-av">
                <EmployeeAvatar
                  employeeId={activeEmployee.member_post_id}
                  avatar={activeEmployee.avatar_resolved}
                  size={22}
                  ariaLabel={activeEmployee.title}
                />
              </span>
            ) : (
              <MessageSquare size={14} strokeWidth={1.7} />
            )}
            <span className="v2-emp-crumb-name">
              {activeEmployee ? activeEmployee.title : t('osV2.l3.independentCrumb')}
            </span>
            {activeEmployee ? (
              <>
                <span className="v2-dot muted" style={{ width: 3.5, height: 3.5 }} aria-hidden="true" />
                <span className="v2-emp-crumb-meta">{t('osV2.backToBoard')}</span>
              </>
            ) : null}
          </button>

          {renderTopReturnChip()}
        </>
      );
    }

    // L1 或其他一级空间：轻品牌脉搏胶囊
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
                    <span className="v2-pulse-sub" data-testid="v2-pulse-running">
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

  return (
    <header className="v2-topbar" data-testid="v2-topbar">
      <div className="v2-top-left">{renderLeftContext()}</div>

      <div className="v2-top-right">
        <button
          type="button"
          className="v2-pill v2-search-trigger"
          data-testid="v2-search-trigger"
          title={`${t('osV2.searchPlaceholder')} (⌘K)`}
          aria-label={t('osV2.searchPlaceholder')}
          onClick={onOpenSearch}
        >
          <span style={{ display: 'inline-flex', alignItems: 'center', gap: 7 }}>
            <Search size={14} strokeWidth={1.6} />
            <span>{t('osV2.searchPlaceholder')}</span>
          </span>
          <span className="v2-kbd">⌘K</span>
        </button>

        {/* 三档标尺：··· 纯图标 + 橙告警点 */}
        <button
          ref={moreBtnRef}
          type="button"
          className={`v2-pill v2-pill-icon ${moreToolsOpen ? 'is-active' : ''}`}
          data-testid="v2-more-tools-btn"
          title={t('osV2.moreTools')}
          aria-label={t('osV2.moreTools')}
          aria-expanded={moreToolsOpen}
          onClick={() => {
            const rect = moreBtnRef.current?.getBoundingClientRect();
            if (rect) onToggleMoreTools(rect);
          }}
        >
          <MoreHorizontal size={16} strokeWidth={1.8} />
          {hasMoreToolsAlert ? <span className="v2-alert-dot" data-testid="v2-more-alert-dot" /> : null}
        </button>

        {/* 第二档专有短锚词：◫ 1.0 */}
        <button
          type="button"
          className="v2-pill v2-switch-v1-btn"
          data-testid="switch-to-v1-btn"
          title={t('osV2.switchToV1Tooltip')}
          aria-label={t('osV2.switchToV1Tooltip')}
          onClick={onSwitchToV1}
        >
          <LayoutPanelLeft size={14} strokeWidth={1.6} />
          <span>{t('osV2.switchToV1')}</span>
        </button>

        {/* 第一档纯图标：☀/☾ */}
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

        {/* 第一档纯图标：⚙ */}
        <button
          type="button"
          className={`v2-pill v2-pill-icon ${nav.space === 'settings' ? 'is-active' : ''}`}
          data-testid="v2-settings-btn"
          title={t('osV2.settings')}
          aria-label={t('osV2.settings')}
          onClick={onOpenSettings}
        >
          <Settings size={15} strokeWidth={1.6} />
        </button>
      </div>
    </header>
  );
}
