/**
 * OsV2Dock — Frago OS 2.0 底部悬浮 4 项 Dock。
 *
 * 严格锁定 4 项顺位（放行单 PM-RELEASE-20261220-FRAGO-OS-V2 §2）：
 * 1. Employee（默认主空间）
 * 2. 配方
 * 3. 文件和数据
 * 4. Todo 和 Schedule
 */

import { useTranslation } from 'react-i18next';
import { Briefcase, FolderTree, LayoutGrid, ListChecks } from 'lucide-react';
import type { OsV2SpaceId } from './OsV2SwitchMap';

export interface OsV2DockProps {
  activeSpace: OsV2SpaceId;
  pendingDecisionCount: number;
  runningTaskCount: number;
  runningEmployeeCount?: number;
  totalEmployeeCount?: number;
  isEmployeeSubView?: boolean;
  onSelectSpace: (space: 'employee' | 'recipes' | 'files_data' | 'todo_schedule') => void;
}

export default function OsV2Dock({
  activeSpace,
  pendingDecisionCount,
  runningTaskCount,
  runningEmployeeCount,
  totalEmployeeCount,
  isEmployeeSubView = false,
  onSelectSpace,
}: OsV2DockProps) {
  const { t } = useTranslation();
  const runningBadgeCount = runningEmployeeCount ?? runningTaskCount;
  const employeeTooltip =
    isEmployeeSubView && typeof totalEmployeeCount === 'number'
      ? t('osV2.dock.employeeHallTooltip', { n: totalEmployeeCount })
      : t('osV2.dock.employee');

  const items: Array<{
    id: 'employee' | 'recipes' | 'files_data' | 'todo_schedule';
    testId: string;
    label: string;
    title: string;
    icon: JSX.Element;
  }> = [
    {
      id: 'employee',
      testId: 'v2-dock-employee',
      label: t('osV2.dock.employee'),
      title: employeeTooltip,
      icon: <Briefcase size={16} strokeWidth={1.6} />,
    },
    {
      id: 'recipes',
      testId: 'v2-dock-recipes',
      label: t('osV2.dock.recipes'),
      title: t('osV2.dock.recipes'),
      icon: <LayoutGrid size={16} strokeWidth={1.6} />,
    },
    {
      id: 'files_data',
      testId: 'v2-dock-files',
      label: t('osV2.dock.filesData'),
      title: t('osV2.dock.filesData'),
      icon: <FolderTree size={16} strokeWidth={1.6} />,
    },
    {
      id: 'todo_schedule',
      testId: 'v2-dock-todo-schedule',
      label: t('osV2.dock.todoSchedule'),
      title: t('osV2.dock.todoSchedule'),
      icon: <ListChecks size={16} strokeWidth={1.6} />,
    },
  ];

  return (
    <div className="v2-dock-wrap" role="navigation" aria-label="Frago OS 2.0 Dock">
      <div className="v2-dock" data-testid="v2-dock">
        {items.map((item) => {
          const isActive = activeSpace === item.id;
          return (
            <button
              key={item.id}
              type="button"
              className={`v2-dock-item ${isActive ? 'active' : ''}`}
              data-testid={item.testId}
              title={item.title}
              aria-current={isActive ? 'page' : undefined}
              onClick={() => onSelectSpace(item.id)}
            >
              {item.icon}
              <span className="v2-dock-label">{item.label}</span>
              {item.id === 'employee' && pendingDecisionCount > 0 ? (
                <span className="v2-dock-badge amber" data-testid="v2-dock-decision-badge">
                  {pendingDecisionCount}
                </span>
              ) : item.id === 'employee' && runningBadgeCount > 0 ? (
                <span className="v2-dock-badge green" data-testid="v2-dock-running-badge">
                  {runningBadgeCount}
                </span>
              ) : null}
            </button>
          );
        })}
      </div>
    </div>
  );
}
