/**
 * OsV2TodoScheduleSpace — Dock 4 Todo 和 Schedule 空间。
 *
 * 顶部轻分段切换「双栏总览 / Todo 事务 / Schedule 定时任务」，
 * 100% 挂载真实 `TodoPage` 与 `SchedulePage`。
 */

import { useTranslation } from 'react-i18next';
import { Clock, Columns2, ListChecks } from 'lucide-react';
import { TodoPage } from '@/components/todos';
import { SchedulePage } from '@/components/schedules';
import type { OsV2TodoScheduleTab } from './OsV2SwitchMap';

export interface OsV2TodoScheduleSpaceProps {
  activeTab: OsV2TodoScheduleTab;
  onChangeTab: (tab: OsV2TodoScheduleTab) => void;
}

export default function OsV2TodoScheduleSpace({
  activeTab,
  onChangeTab,
}: OsV2TodoScheduleSpaceProps) {
  const { t } = useTranslation();

  return (
    <div className="v2-container--full" data-testid="v2-todo-schedule-space">
      <div className="v2-space-bar">
        <div className="v2-segmented" role="tablist">
          <button
            type="button"
            role="tab"
            aria-selected={activeTab === 'overview'}
            className={`v2-seg-btn ${activeTab === 'overview' ? 'active' : ''}`}
            data-testid="v2-ts-tab-overview"
            onClick={() => onChangeTab('overview')}
          >
            <Columns2 size={14} strokeWidth={1.6} />
            <span>{t('osV2.spaces.todoOverview')}</span>
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={activeTab === 'todos'}
            className={`v2-seg-btn ${activeTab === 'todos' ? 'active' : ''}`}
            data-testid="v2-ts-tab-todos"
            onClick={() => onChangeTab('todos')}
          >
            <ListChecks size={14} strokeWidth={1.6} />
            <span>{t('osV2.spaces.todoList')}</span>
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={activeTab === 'schedules'}
            className={`v2-seg-btn ${activeTab === 'schedules' ? 'active' : ''}`}
            data-testid="v2-ts-tab-schedules"
            onClick={() => onChangeTab('schedules')}
          >
            <Clock size={14} strokeWidth={1.6} />
            <span>{t('osV2.spaces.scheduleList')}</span>
          </button>
        </div>
      </div>

      {activeTab === 'overview' ? (
        <div className="v2-todo-overview-grid" data-testid="v2-ts-overview-grid">
          <div className="v2-space-host">
            <TodoPage compactInV2 />
          </div>
          <div className="v2-space-host">
            <SchedulePage compactInV2 />
          </div>
        </div>
      ) : activeTab === 'todos' ? (
        <div className="v2-space-host">
          <TodoPage compactInV2 />
        </div>
      ) : (
        <div className="v2-space-host">
          <SchedulePage compactInV2 />
        </div>
      )}
    </div>
  );
}
