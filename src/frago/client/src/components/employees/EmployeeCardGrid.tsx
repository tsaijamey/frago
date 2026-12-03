/**
 * EmployeeCardGrid — 「员工」方形卡片网格（3×N ~ 5×N）与顶部搜索/状态筛选/队列胶囊。
 *
 * 严格 1:1 复现权威原型与 PM-RELEASE-20261202-EMPLOYEE-GRID-MODAL-1（阶段 1 + 阶段 4）：
 * - 顶部全局搜索框匹配：① 员工名/ID/职责；② 名下会话标题（在卡片底部置顶高亮）；③ 管辖知识域/配方；
 * - 顶部右侧状态筛选（全部 / 运行中 / 待拍板）+ 浮窗队列胶囊（含 FIFO 排队 Popover）；
 * - 方形卡片（近 1:1 比例）：64px 圆形头像 + 员工名与精简头衔 + 右上角详情设置 + 左上角待拍板徽标
 *   + 底部最多 3 条单行会话与绿点活跃态（无内部滚动条、严禁左侧竖条 `userdir-ui-no-side-accent`）；
 * - 点击卡片主体或底部单行会话均在「员工」界面内原地放大展开，不再跳转全局 Sessions。
 */

import { Fragment, useEffect, useMemo, useRef, useState, type ReactNode } from 'react';
import { Pencil, Search, SlidersHorizontal, X } from 'lucide-react';
import type { EmployeePost } from '@/hooks/useEmployees';
import type { WorkbenchSession } from '@/hooks/useWorkbenchSessions';
import { activityTs } from '@/hooks/useWorkbenchSessions';
import type { EmployeeModalQueueItem } from '@/utils/employeeModalQueue';
import { stripTextQuoteBlocks } from '@/utils/textQuoteBlocks';
import { stripWebBridgeContext } from '@/utils/webBridgeContext';
import EmployeeAvatar from './EmployeeAvatar';

export type EmployeeGridStatusFilter = 'all' | 'active' | 'pending';

function isSessionActive(s: WorkbenchSession): boolean {
  return (
    s.status === 'running' ||
    s.lifecycle_state === 'running' ||
    s.lifecycle_state === 'queued' ||
    Boolean(s.has_running_worker)
  );
}

function cleanSessionTitle(s: WorkbenchSession): string {
  return stripTextQuoteBlocks(stripWebBridgeContext(s.title)) || s.title;
}

function conciseRole(post: EmployeePost): string {
  const raw = (post.description || post.work_scope || '').trim();
  if (!raw) return post.member_post_id;
  const firstSentence = raw.split(/[。\n；;]/)[0]?.trim() || raw;
  return firstSentence.length > 44 ? `${firstSentence.slice(0, 44)}…` : firstSentence;
}

function highlightText(text: string, query: string): ReactNode {
  const needle = query.trim();
  if (!needle) return text;
  const lower = text.toLowerCase();
  const qLower = needle.toLowerCase();
  const idx = lower.indexOf(qLower);
  if (idx === -1) return text;
  return (
    <Fragment>
      {text.slice(0, idx)}
      <mark className="emp-hl">{text.slice(idx, idx + needle.length)}</mark>
      {text.slice(idx + needle.length)}
    </Fragment>
  );
}

export interface EmployeeMatchResult {
  matched: boolean;
  hitSessionIds: Set<string>;
  hitDomain: string | null;
  hitRecipe: string | null;
  sessions: WorkbenchSession[];
}

export function evaluateEmployeeMatch(
  post: EmployeePost,
  empSessions: WorkbenchSession[],
  rawQuery: string
): EmployeeMatchResult {
  const q = rawQuery.trim().toLowerCase();
  const hitSessionIds = new Set<string>();
  if (!q) {
    return {
      matched: true,
      hitSessionIds,
      hitDomain: null,
      hitRecipe: null,
      sessions: empSessions,
    };
  }

  let matched = false;
  if (
    post.title.toLowerCase().includes(q) ||
    post.member_post_id.toLowerCase().includes(q) ||
    (post.description || '').toLowerCase().includes(q) ||
    (post.work_scope || '').toLowerCase().includes(q)
  ) {
    matched = true;
  }

  for (const s of empSessions) {
    const ttl = cleanSessionTitle(s);
    if (ttl.toLowerCase().includes(q)) {
      hitSessionIds.add(s.session_id);
      matched = true;
    }
  }

  const hitDomain =
    (post.knowledge_domains ?? []).find((d) => d.toLowerCase().includes(q)) ?? null;
  if (hitDomain) matched = true;

  const hitRecipe = (post.recipes ?? []).find((r) => r.toLowerCase().includes(q)) ?? null;
  if (hitRecipe) matched = true;

  return {
    matched,
    hitSessionIds,
    hitDomain,
    hitRecipe,
    sessions: empSessions,
  };
}

export interface EmployeeCardGridProps {
  employees: EmployeePost[];
  sessionsByEmployee: Map<string, WorkbenchSession[]>;
  queue: EmployeeModalQueueItem[];
  durationSec: number;
  searchQuery: string;
  onSearchQueryChange: (q: string) => void;
  statusFilter: EmployeeGridStatusFilter;
  onStatusFilterChange: (next: EmployeeGridStatusFilter) => void;
  onFocusEmployee: (post: EmployeePost, sessionId?: string) => void;
  onOpenDetail: (post: EmployeePost) => void;
  onChangeAvatar: (post: EmployeePost) => void;
  onOpenQueueHead: () => void;
  onOpenQueueByEmployee: (employeeId: string) => void;
  scrollContainerRef?: React.RefObject<HTMLDivElement>;
}

export default function EmployeeCardGrid({
  employees,
  sessionsByEmployee,
  queue,
  durationSec,
  searchQuery,
  onSearchQueryChange,
  statusFilter,
  onStatusFilterChange,
  onFocusEmployee,
  onOpenDetail,
  onChangeAvatar,
  onOpenQueueHead,
  onOpenQueueByEmployee,
  scrollContainerRef,
}: EmployeeCardGridProps) {
  const [queuePopoverOpen, setQueuePopoverOpen] = useState(false);
  const queueWrapRef = useRef<HTMLDivElement | null>(null);
  const searchInputRef = useRef<HTMLInputElement | null>(null);

  useEffect(() => {
    if (!queuePopoverOpen) return;
    const onDocDown = (e: MouseEvent) => {
      const target = e.target as Node | null;
      if (queueWrapRef.current && target && !queueWrapRef.current.contains(target)) {
        setQueuePopoverOpen(false);
      }
    };
    document.addEventListener('mousedown', onDocDown);
    return () => document.removeEventListener('mousedown', onDocDown);
  }, [queuePopoverOpen]);

  const queueIndexByEmp = useMemo(() => {
    const map = new Map<string, number>();
    queue.forEach((item, idx) => {
      if (!map.has(item.employeeId)) {
        map.set(item.employeeId, idx);
      }
    });
    return map;
  }, [queue]);

  const employeeById = useMemo(() => {
    const map = new Map<string, EmployeePost>();
    for (const e of employees) map.set(e.member_post_id, e);
    return map;
  }, [employees]);

  const { visible, counts } = useMemo(() => {
    const allEntries = employees.map((emp) => {
      const empSessions = sessionsByEmployee.get(emp.member_post_id) ?? [];
      const matchInfo = evaluateEmployeeMatch(emp, empSessions, searchQuery);
      const hasActive =
        (emp.session_counts?.active ?? emp.active_session_ids?.length ?? 0) > 0 ||
        empSessions.some(isSessionActive);
      const hasPending = queueIndexByEmp.has(emp.member_post_id);
      return { emp, matchInfo, hasActive, hasPending };
    });

    const nextCounts = {
      all: allEntries.length,
      active: allEntries.filter((x) => x.hasActive).length,
      pending: allEntries.filter((x) => x.hasPending).length,
    };

    const nextVisible = allEntries.filter((x) => {
      if (!x.matchInfo.matched) return false;
      if (statusFilter === 'active' && !x.hasActive) return false;
      if (statusFilter === 'pending' && !x.hasPending) return false;
      return true;
    });

    return { visible: nextVisible, counts: nextCounts };
  }, [employees, sessionsByEmployee, searchQuery, statusFilter, queueIndexByEmp]);

  return (
    <div className="flex min-h-0 flex-1 flex-col">
      {/* 顶部全局搜索 + 状态筛选 + 浮窗队列胶囊 */}
      <div className="emp-toolbar" data-testid="emp-toolbar">
        <div className="emp-search-box">
          <Search size={14} strokeWidth={1.7} style={{ color: 'var(--text-muted)', flexShrink: 0 }} />
          <input
            ref={searchInputRef}
            type="text"
            className="emp-search-inp"
            data-testid="emp-search-input"
            value={searchQuery}
            placeholder="搜索员工名称、岗位职责、会话标题、知识域或配方…"
            onChange={(e) => onSearchQueryChange(e.target.value)}
          />
          {searchQuery ? (
            <button
              type="button"
              className="emp-search-clear"
              data-testid="emp-search-clear"
              title="清空搜索"
              aria-label="清空搜索"
              onClick={() => {
                onSearchQueryChange('');
                searchInputRef.current?.focus();
              }}
            >
              <X size={12} strokeWidth={1.8} />
            </button>
          ) : null}
        </div>

        <div className="emp-toolbar-aux">
          <div
            className="emp-filter-seg"
            role="tablist"
            aria-label="员工状态筛选"
            data-testid="emp-status-filter"
          >
            <button
              type="button"
              role="tab"
              aria-selected={statusFilter === 'all'}
              className={`emp-filter-btn ${statusFilter === 'all' ? 'on' : ''}`}
              data-testid="emp-filter-all"
              onClick={() => onStatusFilterChange('all')}
            >
              全部 <span className="cnt">{counts.all}</span>
            </button>
            <button
              type="button"
              role="tab"
              aria-selected={statusFilter === 'active'}
              className={`emp-filter-btn ${statusFilter === 'active' ? 'on' : ''}`}
              data-testid="emp-filter-active"
              onClick={() => onStatusFilterChange('active')}
            >
              <span className="emp-dot-live" />
              运行中 <span className="cnt">{counts.active}</span>
            </button>
            <button
              type="button"
              role="tab"
              aria-selected={statusFilter === 'pending'}
              className={`emp-filter-btn ${statusFilter === 'pending' ? 'on' : ''}`}
              data-testid="emp-filter-pending"
              onClick={() => onStatusFilterChange('pending')}
            >
              <span className="emp-dot-warn" />
              待拍板 <span className="cnt">{counts.pending}</span>
            </button>
          </div>

          <div className="emp-queue-wrap" ref={queueWrapRef}>
            <button
              type="button"
              className={`emp-queue-capsule ${queue.length > 0 ? 'has-items' : ''}`}
              data-testid="emp-queue-capsule"
              title="查看或唤起多员工交互浮窗队列"
              onClick={() => {
                if (queue.length > 0) setQueuePopoverOpen((v) => !v);
              }}
            >
              <span
                className={queue.length > 0 ? 'emp-dot-warn' : 'emp-dot-live'}
                style={queue.length === 0 ? { background: 'var(--text-dim)' } : undefined}
              />
              <span>待拍板队列</span>
              <span className="num">· {queue.length}</span>
            </button>

            {queuePopoverOpen && queue.length > 0 ? (
              <div className="emp-queue-popover" data-testid="emp-queue-popover">
                <div className="emp-qpop-hd">
                  <span className="t">待拍板队列（FIFO · {queue.length}）</span>
                  <span className="s">按触发先后顺序弹出</span>
                </div>
                <div className="emp-qpop-list">
                  {queue.map((item, idx) => {
                    const emp = employeeById.get(item.employeeId);
                    const tag =
                      item.triggerKind === 'stop_card'
                        ? '交互卡'
                        : item.triggerKind === 'flowchart'
                          ? '流程图'
                          : '预览图';
                    return (
                      <button
                        key={item.id}
                        type="button"
                        className="emp-qpop-item"
                        data-testid={`emp-qpop-item-${idx}`}
                        onClick={() => {
                          setQueuePopoverOpen(false);
                          onOpenQueueByEmployee(item.employeeId);
                        }}
                      >
                        <span className="emp-qpop-rank">#{idx + 1}</span>
                        <EmployeeAvatar
                          employeeId={item.employeeId}
                          avatar={emp?.avatar_resolved}
                          size={24}
                          ariaLabel={emp?.title || item.employeeId}
                        />
                        <span className="emp-qpop-meta">
                          <span className="nm">
                            <span className="truncate">{emp?.title || item.employeeId}</span>
                            <span className="emp-qpop-tag">{tag}</span>
                          </span>
                          <span className="sub">
                            {item.sourceType === 'worker'
                              ? `关联任务 · ${item.workerTaskTitle || item.sessionTitle}`
                              : item.title}
                          </span>
                        </span>
                      </button>
                    );
                  })}
                </div>
                <div className="emp-qpop-foot">
                  <span style={{ fontSize: 11, color: 'var(--text-muted)' }}>
                    倒计时：{durationSec}s
                  </span>
                  <button
                    type="button"
                    className="emp-btn emp-btn-primary"
                    style={{ height: 26, padding: '0 10px', fontSize: 11.5 }}
                    data-testid="emp-qpop-open-head-btn"
                    onClick={() => {
                      setQueuePopoverOpen(false);
                      onOpenQueueHead();
                    }}
                  >
                    立即处理队首
                  </button>
                </div>
              </div>
            ) : null}
          </div>
        </div>
      </div>

      {/* 下方 3×N ~ 5×N 方形员工卡片网格（纵向自然滚动） */}
      <div className="emp-grid-scroll" ref={scrollContainerRef}>
        {!visible.length ? (
          <div className="emp-search-empty" data-testid="emp-search-empty">
            <Search size={22} strokeWidth={1.6} style={{ color: 'var(--text-muted)' }} />
            <div className="t">未找到匹配的数字员工</div>
            <div className="d">
              尝试搜索员工名称、岗位职责、会话标题、知识域或配方名称。
            </div>
            <button
              type="button"
              className="emp-btn"
              data-testid="emp-empty-reset-btn"
              onClick={() => {
                onSearchQueryChange('');
                onStatusFilterChange('all');
              }}
            >
              清除搜索与筛选
            </button>
          </div>
        ) : (
          <div className="emp-card-grid" data-testid="emp-card-grid">
            {visible.map(({ emp, matchInfo }) => {
              const qIdx = queueIndexByEmp.get(emp.member_post_id);
              const hasPending = qIdx !== undefined;
              const roleText = conciseRole(emp);

              // 排序：搜索命中优先 > 运行中绿点优先 > 最近活动倒序，最多展示 3 条单行会话
              const sortedSessions = [...matchInfo.sessions]
                .sort((a, b) => {
                  const aHit = matchInfo.hitSessionIds.has(a.session_id) ? 1 : 0;
                  const bHit = matchInfo.hitSessionIds.has(b.session_id) ? 1 : 0;
                  if (aHit !== bHit) return bHit - aHit;
                  const aAct = isSessionActive(a) ? 1 : 0;
                  const bAct = isSessionActive(b) ? 1 : 0;
                  if (aAct !== bAct) return bAct - aAct;
                  return activityTs(b) - activityTs(a);
                })
                .slice(0, 3);

              return (
                <div
                  key={emp.member_post_id}
                  className={`emp-sq-card ${hasPending ? 'has-pending' : ''}`}
                  role="button"
                  tabIndex={0}
                  data-testid={`emp-card-${emp.member_post_id}`}
                  data-emp-id={emp.member_post_id}
                  title={`原地展开「${emp.title}」工作区`}
                  onClick={() => onFocusEmployee(emp)}
                  onKeyDown={(e) => {
                    if (e.key === 'Enter' || e.key === ' ') {
                      e.preventDefault();
                      onFocusEmployee(emp);
                    }
                  }}
                >
                  <div className="emp-sq-top">
                    {hasPending ? (
                      <button
                        type="button"
                        className="emp-sq-pending"
                        data-testid={`emp-card-pending-${emp.member_post_id}`}
                        title={`该员工在待拍板队列第 ${qIdx + 1} 位，点击优先检视`}
                        onClick={(e) => {
                          e.stopPropagation();
                          onOpenQueueByEmployee(emp.member_post_id);
                        }}
                      >
                        <span className="dot" />
                        待拍板 · #{qIdx + 1}
                      </button>
                    ) : (
                      <span />
                    )}
                    <button
                      type="button"
                      className="emp-sq-settings"
                      data-testid={`emp-card-settings-${emp.member_post_id}`}
                      title="员工详情与设置"
                      aria-label={`员工详情与设置 ${emp.title}`}
                      onClick={(e) => {
                        e.stopPropagation();
                        onOpenDetail(emp);
                      }}
                    >
                      <SlidersHorizontal size={14} strokeWidth={1.6} />
                    </button>
                  </div>

                  <div className="emp-sq-center">
                    <div className="emp-sq-av-wrap">
                      <EmployeeAvatar
                        asButton
                        employeeId={emp.member_post_id}
                        avatar={emp.avatar_resolved}
                        size={64}
                        className="emp-av-card"
                        testId={`emp-card-avatar-${emp.member_post_id}`}
                        title={`更换「${emp.title}」头像`}
                        ariaLabel={`更换 ${emp.title} 头像`}
                        onClick={(e) => {
                          e.stopPropagation();
                          onChangeAvatar(emp);
                        }}
                        overlay={
                          <span className="emp-av-card-badge" aria-hidden="true">
                            <Pencil size={10} strokeWidth={2.2} />
                          </span>
                        }
                      />
                    </div>
                    <div className="emp-sq-name">{highlightText(emp.title, searchQuery)}</div>
                    <div className="emp-sq-role">{highlightText(roleText, searchQuery)}</div>
                    {matchInfo.hitDomain ? (
                      <span
                        className="emp-sq-hit-pill"
                        data-testid={`emp-card-hit-domain-${emp.member_post_id}`}
                      >
                        知识域 · {highlightText(matchInfo.hitDomain, searchQuery)}
                      </span>
                    ) : matchInfo.hitRecipe ? (
                      <span
                        className="emp-sq-hit-pill"
                        data-testid={`emp-card-hit-recipe-${emp.member_post_id}`}
                      >
                        配方 · {highlightText(matchInfo.hitRecipe, searchQuery)}
                      </span>
                    ) : null}
                  </div>

                  <div
                    className="emp-sq-sessions"
                    data-testid={`emp-card-sessions-${emp.member_post_id}`}
                  >
                    {sortedSessions.length ? (
                      sortedSessions.map((s, idx) => {
                        const active = isSessionActive(s);
                        const isHit = matchInfo.hitSessionIds.has(s.session_id);
                        const ttl = cleanSessionTitle(s);
                        return (
                          <button
                            key={s.session_id}
                            type="button"
                            className={`emp-sq-srow ${active ? 'is-active-row' : ''} ${
                              isHit ? 'is-hit' : ''
                            }`}
                            data-testid={`emp-card-session-${emp.member_post_id}-${idx}`}
                            title={ttl}
                            onClick={(e) => {
                              e.stopPropagation();
                              onFocusEmployee(emp, s.session_id);
                            }}
                          >
                            <span
                              className={`emp-sq-sdot ${active ? 'is-active' : ''}`}
                              aria-label={active ? '运行中' : '空闲'}
                            />
                            <span className="emp-sq-stitle">
                              {highlightText(ttl, searchQuery)}
                            </span>
                          </button>
                        );
                      })
                    ) : (
                      <div className="emp-sq-sempty">暂无近期会话</div>
                    )}
                  </div>
                </div>
              );
            })}
          </div>
        )}
      </div>
    </div>
  );
}
