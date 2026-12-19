/**
 * OsV2EmployeeSpace — Employee L1 员工平铺画布。
 *
 * 严格落实：
 * - P1-2: 20+ 员工真实规模排序（待拍板 → 运转中 → 最近活跃倒序 → 零会话沉底）、搜索、筛选、`⋯` 收口管理；
 * - C-1: 四组筛选（待拍板 / 运转中 / 近期活跃 / 零会话）严格互斥归桶，四组之和恒等于员工总数；
 * - P1-5: 工具条提供「独立会话 (N)」入口，不新增第 5 个 Dock 项。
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
import { syncEmployeeLedger, type EmployeePost } from '@/hooks/useEmployees';
import type { WorkbenchSession } from '@/hooks/useWorkbenchSessions';
import { useUIStore } from '@/stores/uiStore';
import EmployeeAvatar from '@/components/employees/EmployeeAvatar';
import { shortAge } from '@/components/sessionWorkbench/SessionItem';
import {
  classifyEmployeeBucket,
  computeL1BucketCounts,
  getEmployeeActiveSessions,
  getEmployeeLatestActivityMs,
  getEmployeeTotalSessions,
  type L1EmployeeFilter,
} from './osV2Logic';

export interface OsV2EmployeeSpaceProps {
  sortedEmployees: EmployeePost[];
  sessionsByEmployee: Map<string, WorkbenchSession[]>;
  pendingDecisionEmployeeIds: Set<string>;
  independentCount: number;
  loading: boolean;
  error: string | null;
  onSelectEmployee: (employeeId: string) => void;
  onOpenIndependent: () => void;
  onCreateEmployee: () => void;
  onEditEmployee: (emp: EmployeePost) => void;
  onChangeAvatar: (emp: EmployeePost) => void;
  onReload: () => void;
}

export default function OsV2EmployeeSpace({
  sortedEmployees,
  sessionsByEmployee,
  pendingDecisionEmployeeIds,
  independentCount,
  loading,
  error,
  onSelectEmployee,
  onOpenIndependent,
  onCreateEmployee,
  onEditEmployee,
  onChangeAvatar,
  onReload,
}: OsV2EmployeeSpaceProps) {
  const { t } = useTranslation();
  const showToast = useUIStore((s) => s.showToast);

  const [filter, setFilter] = useState<L1EmployeeFilter>('all');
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

  const counts = useMemo(
    () =>
      computeL1BucketCounts(
        sortedEmployees,
        sessionsByEmployee,
        pendingDecisionEmployeeIds
      ),
    [sortedEmployees, sessionsByEmployee, pendingDecisionEmployeeIds]
  );

  const filteredEmployees = useMemo(() => {
    const q = query.trim().toLowerCase();
    return sortedEmployees.filter((emp) => {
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
      const hay = [
        emp.title,
        emp.member_post_id,
        emp.description,
        emp.work_scope,
        ...(emp.knowledge_domains ?? []),
        ...(emp.recipes ?? []),
      ]
        .join(' ')
        .toLowerCase();
      return hay.includes(q);
    });
  }, [sortedEmployees, sessionsByEmployee, pendingDecisionEmployeeIds, filter, query]);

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

  return (
    <div className="v2-container" data-testid="v2-l1-employee-space">
      <div className="v2-l1-toolbar">
        <div className="v2-l1-filters" role="tablist" aria-label="Employee status filter">
          {filterButtons.map((btn) => (
            <button
              key={btn.id}
              type="button"
              role="tab"
              aria-selected={filter === btn.id}
              className={`v2-filter-chip ${filter === btn.id ? 'active' : ''}`}
              data-testid={`v2-l1-filter-${btn.id}`}
              onClick={() => setFilter(btn.id)}
            >
              {btn.dot ? <span className={`v2-dot ${btn.dot}`} /> : null}
              <span>{btn.label}</span>
              <span data-testid={`v2-l1-count-${btn.id}`} style={{ opacity: 0.78 }}>
                {btn.count}
              </span>
            </button>
          ))}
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
        <div className="v2-emp-grid" data-testid="v2-l1-grid">
          {filteredEmployees.map((emp) => {
            const empSessions = sessionsByEmployee.get(emp.member_post_id) ?? [];
            const bucket = classifyEmployeeBucket(
              emp,
              empSessions,
              pendingDecisionEmployeeIds
            );
            const total = getEmployeeTotalSessions(emp, empSessions);
            const active = getEmployeeActiveSessions(emp, empSessions);
            const latestMs = getEmployeeLatestActivityMs(emp, empSessions);
            const desc = (emp.description || emp.work_scope || '').trim();
            const isMenuOpen = openMenuId === emp.member_post_id;
            const isSyncing = syncingId === emp.member_post_id;

            const badge =
              bucket === 'decision' ? (
                <span className="v2-badge amber">
                  <span className="v2-dot amber" />
                  {t('osV2.l1.statusDecision')}
                </span>
              ) : bucket === 'running' ? (
                <span className="v2-badge green">
                  <span className="v2-dot green" />
                  {t('osV2.l1.statusRunning')}
                </span>
              ) : bucket === 'recent' ? (
                <span className="v2-badge">{t('osV2.l1.statusRecent')}</span>
              ) : (
                <span className="v2-badge">{t('osV2.l1.statusZero')}</span>
              );

            return (
              <div
                key={emp.member_post_id}
                role="button"
                tabIndex={0}
                className={`v2-tile is-clickable v2-emp-card ${
                  bucket === 'decision' ? 'has-decision' : ''
                } ${bucket === 'zero' ? 'is-zero' : ''}`}
                data-testid={`v2-emp-card-${emp.member_post_id}`}
                data-bucket={bucket}
                onClick={() => onSelectEmployee(emp.member_post_id)}
                onKeyDown={(e) => {
                  if (e.key === 'Enter' || e.key === ' ') {
                    e.preventDefault();
                    onSelectEmployee(emp.member_post_id);
                  }
                }}
              >
                <div className="v2-emp-head">
                  <EmployeeAvatar
                    employeeId={emp.member_post_id}
                    avatar={emp.avatar_resolved}
                    size={40}
                    ariaLabel={emp.title}
                  />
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

                <div>
                  <div className="v2-emp-name" title={emp.title}>
                    {emp.title}
                  </div>
                  {desc ? (
                    <div className="v2-emp-desc" title={desc}>
                      {desc}
                    </div>
                  ) : null}
                </div>

                <div className="v2-emp-foot">
                  <span>
                    {total > 0
                      ? t('osV2.l1.sessionSummary', { active, total })
                      : t('osV2.l1.noSessionsYet')}
                  </span>
                  <span>{latestMs > 0 ? shortAge(latestMs) : '—'}</span>
                </div>
              </div>
            );
          })}
        </div>
      )}
    </div>
  );
}
