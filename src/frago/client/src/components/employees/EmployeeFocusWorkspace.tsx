/**
 * EmployeeFocusWorkspace — 员工卡片原地放大聚焦工作区（阶段 4A）。
 *
 * 严格遵循 `employee-inline-expand-spec.md` 与 `in-flight-request-and-timer-cross-session-bleed`：
 * 1. 留在「员工」视图内原地展开，左上角固定 `← 返回员工网格` 按钮一键返回网格；
 * 2. 左侧展示该员工「最近 24 小时」会话过滤清单（支持切换「全部」与关键词过滤），高亮选中会话；
 * 3. 右侧复用既有 `useWorkbenchRecords` + `useDecisionCards` + `RecordStream` + `Composer`，
 *    不带全局 Sessions 的左侧导航和重型壳子；
 * 4. 切换会话时通过 `InlineSessionPane key={selectedSession.session_id}` 强制卸载重建并触发
 *    `AbortController` 与定时器清理，彻底杜绝跨会话请求与定时器串流。
 */

import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { ArrowLeft, Loader2, Plus, Search, SlidersHorizontal } from 'lucide-react';
import type { EmployeePost } from '@/hooks/useEmployees';
import { useEmployeeSessions } from '@/hooks/useEmployeeSessions';
import {
  TODAY_WINDOW_MS,
  activityTs,
  isSessionAlive,
  type WorkbenchSession,
} from '@/hooks/useWorkbenchSessions';
import { useWorkbenchRecords } from '@/hooks/useWorkbenchRecords';
import { useDecisionCards } from '@/hooks/useDecisionCards';
import { DecisionCardContext } from '@/components/sessionWorkbench/DecisionCard';
import RecordStream from '@/components/sessionWorkbench/RecordStream';
import Composer from '@/components/sessionWorkbench/Composer';
import { shortAge } from '@/components/sessionWorkbench/SessionItem';
import { stripTextQuoteBlocks } from '@/utils/textQuoteBlocks';
import { stripWebBridgeContext } from '@/utils/webBridgeContext';
import EmployeeAvatar from './EmployeeAvatar';

type SessionTimeWindow = '24h' | 'all';

function isSessionRunning(s: WorkbenchSession): boolean {
  return (
    s.status === 'running' ||
    s.lifecycle_state === 'running' ||
    s.lifecycle_state === 'queued' ||
    Boolean(s.has_running_worker)
  );
}

function isSessionError(s: WorkbenchSession): boolean {
  return s.status === 'error' || s.lifecycle_state === 'error';
}

function cleanTitle(s: WorkbenchSession): string {
  return stripTextQuoteBlocks(stripWebBridgeContext(s.title)) || s.title;
}

interface InlineSessionPaneProps {
  session: WorkbenchSession;
}

/**
 * 独立轻量化内嵌会话面板（按 `key={session.session_id}` 挂载，彻底防止会话切换串流）。
 */
function InlineSessionPane({ session }: InlineSessionPaneProps) {
  const running = isSessionRunning(session);
  const errored = !running && isSessionError(session);
  const live = isSessionAlive(session) || running;

  const {
    records,
    recordsSessionId,
    loading,
    loadingOlder,
    hasOlder,
    error,
    loadOlder,
    reload,
    awaitingAgent,
    outbound,
    trails,
    deliveredAt,
    markSent,
    markQueued,
    settleSent,
    clearSent,
  } = useWorkbenchRecords(session.session_id, { live });

  // 双保险防跨会话串流：仅当 recordsSessionId 严格匹配当前会话时才渲染记录
  const scopedRecords = recordsSessionId === session.session_id ? records : [];

  const [scrollTarget, setScrollTarget] = useState<{ recordId: string; at: number } | null>(null);

  const cards = useDecisionCards({
    sessionId: session.session_id,
    records: scopedRecords,
    blockedReason: null,
    onSendStart: markSent,
    onSendFailed: clearSent,
  });

  const handleSent = useCallback(
    (outboundId?: string) => {
      settleSent(outboundId);
      void reload();
    },
    [settleSent, reload]
  );

  const handleShowInStream = useCallback((recordId: string) => {
    setScrollTarget({ recordId, at: Date.now() });
  }, []);

  const title = cleanTitle(session);
  const relTime = shortAge(activityTs(session));

  return (
    <div className="empf-main" data-testid="emp-focus-session-pane">
      <div className="empf-main-hd">
        <span
          className={`empf-main-st ${
            running ? 'is-run' : errored ? 'is-err' : session.need_decision ? 'is-wait' : ''
          }`}
        >
          {running
            ? '运行中'
            : errored
              ? '异常'
              : session.need_decision
                ? '待拍板'
                : '已完成'}
        </span>
        <span className="empf-main-ttl" title={title} data-testid="emp-focus-active-session-title">
          {title}
        </span>
        <span className="empf-main-tm">{relTime}</span>
      </div>

      <DecisionCardContext.Provider value={cards.host}>
        <div className="empf-stream-host">
          <RecordStream
            sessionId={session.session_id}
            records={scopedRecords}
            loading={loading}
            loadingOlder={loadingOlder}
            hasOlder={hasOlder}
            error={error}
            onLoadOlder={loadOlder}
            awaitingAgent={awaitingAgent}
            sessionRunning={running}
            trails={trails}
            scrollTarget={scrollTarget}
          />
        </div>

        <div className="empf-composer" data-testid="emp-focus-composer">
          <Composer
            sessionId={session.session_id}
            family={session.family}
            running={running}
            onSendStart={cards.onSendStart}
            onSent={handleSent}
            onSendFailed={cards.onSendFailed}
            onQueued={markQueued}
            deliveredAt={deliveredAt}
            outbound={outbound}
            trails={trails}
            onShowInStream={handleShowInStream}
            answer={cards.answer}
          />
        </div>
      </DecisionCardContext.Provider>
    </div>
  );
}

export interface EmployeeFocusWorkspaceProps {
  employee: EmployeePost;
  /** 来自全局 `workbenchSessions` 的归属该员工的最新会话快照（用于合并实时态）。 */
  workbenchSessions: WorkbenchSession[];
  /** 若从卡片底部点击了某条具体会话进入，初始直接定位到该条会话。 */
  initialSessionId?: string | null;
  /** 该员工在待拍板队列中的位次（-1 表示不在队列中）。 */
  pendingQueueIndex: number;
  onBackToGrid: () => void;
  onOpenDetail: (post: EmployeePost) => void;
  onLaunchSession: (post: EmployeePost) => void;
  onChangeAvatar: (post: EmployeePost) => void;
  onOpenPendingModal: (employeeId: string) => void;
}

export default function EmployeeFocusWorkspace({
  employee,
  workbenchSessions,
  initialSessionId = null,
  pendingQueueIndex,
  onBackToGrid,
  onOpenDetail,
  onLaunchSession,
  onChangeAvatar,
  onOpenPendingModal,
}: EmployeeFocusWorkspaceProps) {
  const empSessionsState = useEmployeeSessions(employee.member_post_id, 'all');
  const [timeWindow, setTimeWindow] = useState<SessionTimeWindow>('24h');
  const [searchQuery, setSearchQuery] = useState('');
  const [selectedSessionId, setSelectedSessionId] = useState<string | null>(initialSessionId);

  // 合并员工接口返回的会话与全局 workbench 最新快照（去重并按活跃时间倒序）
  const allSessions = useMemo(() => {
    const map = new Map<string, WorkbenchSession>();
    for (const s of empSessionsState.sessions) {
      map.set(s.session_id, s);
    }
    for (const s of workbenchSessions) {
      map.set(s.session_id, { ...(map.get(s.session_id) ?? s), ...s });
    }
    return [...map.values()].sort((a, b) => {
      const aRun = isSessionRunning(a) ? 1 : 0;
      const bRun = isSessionRunning(b) ? 1 : 0;
      if (aRun !== bRun) return bRun - aRun;
      return activityTs(b) - activityTs(a);
    });
  }, [empSessionsState.sessions, workbenchSessions]);

  const allSessionsRef = useRef(allSessions);
  allSessionsRef.current = allSessions;
  const pendingInitialSessionRef = useRef<string | null>(initialSessionId ?? null);

  // 切换员工或指定初始会话时重置选中项；若目标会话已就绪且不在 24h 窗内立即切至「全部」
  useEffect(() => {
    setSelectedSessionId(initialSessionId ?? null);
    setSearchQuery('');
    pendingInitialSessionRef.current = initialSessionId ?? null;
    if (initialSessionId) {
      const target = allSessionsRef.current.find((s) => s.session_id === initialSessionId);
      if (target) {
        const cutoff = Date.now() - TODAY_WINDOW_MS;
        const in24h = isSessionRunning(target) || activityTs(target) >= cutoff;
        setTimeWindow(in24h ? '24h' : 'all');
        pendingInitialSessionRef.current = null;
        return;
      }
    }
    setTimeWindow('24h');
  }, [employee.member_post_id, initialSessionId]);

  // 异步会话列表回包后，若待命中的初始会话刚到达且超出 24h 过滤窗，自动切至「全部」并精准选中
  useEffect(() => {
    const pendingId = pendingInitialSessionRef.current;
    if (!pendingId) return;
    const target = allSessions.find((s) => s.session_id === pendingId);
    if (!target) return;
    const cutoff = Date.now() - TODAY_WINDOW_MS;
    const in24h = isSessionRunning(target) || activityTs(target) >= cutoff;
    if (!in24h) {
      setTimeWindow('all');
    }
    setSelectedSessionId(pendingId);
    pendingInitialSessionRef.current = null;
  }, [allSessions]);

  const recent24hSessions = useMemo(() => {
    const cutoff = Date.now() - TODAY_WINDOW_MS;
    return allSessions.filter((s) => isSessionRunning(s) || activityTs(s) >= cutoff);
  }, [allSessions]);

  const visibleSessions = useMemo(() => {
    const base = timeWindow === '24h' ? recent24hSessions : allSessions;
    const q = searchQuery.trim().toLowerCase();
    if (!q) return base;
    return base.filter((s) => cleanTitle(s).toLowerCase().includes(q));
  }, [timeWindow, recent24hSessions, allSessions, searchQuery]);

  // 自动选中当前窗口内第一条会话（若当前无选中；异步等待目标初始会话期间不抢先覆盖）
  useEffect(() => {
    if (!visibleSessions.length) return;
    if (pendingInitialSessionRef.current && empSessionsState.loading) return;
    if (!selectedSessionId || !allSessions.some((s) => s.session_id === selectedSessionId)) {
      setSelectedSessionId(visibleSessions[0].session_id);
    }
  }, [visibleSessions, allSessions, selectedSessionId, empSessionsState.loading]);

  const activeSession = useMemo(
    () =>
      allSessions.find((s) => s.session_id === selectedSessionId) ??
      visibleSessions[0] ??
      null,
    [allSessions, selectedSessionId, visibleSessions]
  );

  const roleDesc = (employee.description || employee.work_scope || '').trim();

  return (
    <div
      className="flex min-h-0 flex-1 flex-col"
      data-testid="emp-focus-workspace"
      data-emp-id={employee.member_post_id}
    >
      {/* 聚焦顶栏：左上角固定「← 返回员工网格」 */}
      <header className="empf-header">
        <button
          type="button"
          className="empf-back"
          data-testid="emp-focus-back-btn"
          onClick={onBackToGrid}
        >
          <ArrowLeft size={13} strokeWidth={1.8} />
          <span>返回员工网格</span>
        </button>

        <div className="empf-id">
          <EmployeeAvatar
            asButton
            employeeId={employee.member_post_id}
            avatar={employee.avatar_resolved}
            size={28}
            testId="emp-focus-avatar"
            title={`更换「${employee.title}」头像`}
            ariaLabel={employee.title}
            onClick={() => onChangeAvatar(employee)}
          />
          <div className="empf-id-meta">
            <h1 data-testid="emp-focus-emp-title">{employee.title}</h1>
            {roleDesc ? <span className="sub">{roleDesc}</span> : null}
          </div>
        </div>

        <div className="empf-acts">
          {pendingQueueIndex >= 0 ? (
            <button
              type="button"
              className="emp-sq-pending"
              data-testid="emp-focus-pending-btn"
              onClick={() => onOpenPendingModal(employee.member_post_id)}
            >
              <span className="dot" />
              待拍板 · #{pendingQueueIndex + 1}
            </button>
          ) : null}

          <button
            type="button"
            className="emp-btn"
            data-testid="emp-focus-detail-btn"
            onClick={() => onOpenDetail(employee)}
          >
            <SlidersHorizontal size={13} strokeWidth={1.6} />
            详情设置
          </button>

          <button
            type="button"
            className="emp-btn emp-btn-primary"
            data-testid="emp-focus-new-session-btn"
            onClick={() => onLaunchSession(employee)}
          >
            <Plus size={14} strokeWidth={1.8} />
            新建会话
          </button>
        </div>
      </header>

      {/* 主体：左侧 24 小时会话清单 + 右侧独立过程流与快速发送区 */}
      <div className="empf-body">
        <aside className="empf-side" data-testid="emp-focus-session-list">
          <div className="empf-side-hd">
            <div className="empf-side-t">
              <span className="t">会话清单</span>
              <span className="cnt">{visibleSessions.length}</span>
            </div>

            <div className="empf-wins" role="tablist" aria-label="会话时间窗">
              <button
                type="button"
                role="tab"
                aria-selected={timeWindow === '24h'}
                className={`empf-win ${timeWindow === '24h' ? 'on' : ''}`}
                data-testid="emp-focus-win-24h"
                onClick={() => setTimeWindow('24h')}
              >
                最近 24 小时 ({recent24hSessions.length})
              </button>
              <button
                type="button"
                role="tab"
                aria-selected={timeWindow === 'all'}
                className={`empf-win ${timeWindow === 'all' ? 'on' : ''}`}
                data-testid="emp-focus-win-all"
                onClick={() => setTimeWindow('all')}
              >
                全部 ({allSessions.length})
              </button>
            </div>

            <div className="empf-search">
              <Search size={13} strokeWidth={1.6} style={{ color: 'var(--text-muted)', flexShrink: 0 }} />
              <input
                type="text"
                className="empf-search-inp"
                data-testid="emp-focus-session-search"
                value={searchQuery}
                onChange={(e) => setSearchQuery(e.target.value)}
                placeholder="过滤该员工会话…"
              />
            </div>
          </div>

          <div className="empf-list">
            {empSessionsState.loading && !allSessions.length ? (
              <div className="empf-empty flex items-center justify-center gap-2">
                <Loader2 size={13} className="cs-spin" />
                <span>加载会话中…</span>
              </div>
            ) : !visibleSessions.length ? (
              <div className="empf-empty" data-testid="emp-focus-empty-list">
                {timeWindow === '24h' && allSessions.length > 0
                  ? '最近 24 小时暂无会话，可切换至「全部」查看历史记录'
                  : '暂无匹配会话'}
              </div>
            ) : (
              visibleSessions.map((s) => {
                const active = activeSession?.session_id === s.session_id;
                const running = isSessionRunning(s);
                const errored = !running && isSessionError(s);
                const ttl = cleanTitle(s);
                const rel = shortAge(activityTs(s));
                return (
                  <button
                    key={s.session_id}
                    type="button"
                    className={`empf-row ${active ? 'on' : ''}`}
                    data-testid={`emp-focus-session-row-${s.session_id}`}
                    onClick={() => setSelectedSessionId(s.session_id)}
                  >
                    <span
                      className={`empf-dot ${
                        running
                          ? 'is-run'
                          : errored
                            ? 'is-err'
                            : s.need_decision
                              ? 'is-wait'
                              : ''
                      }`}
                    />
                    <span className="empf-row-body">
                      <span className="empf-row-ttl" title={ttl}>
                        {ttl}
                      </span>
                      <span className="empf-row-meta">
                        <span
                          className={`empf-st ${
                            running
                              ? 'is-run'
                              : errored
                                ? 'is-err'
                                : s.need_decision
                                  ? 'is-wait'
                                  : ''
                          }`}
                        >
                          {running
                            ? '运行中'
                            : errored
                              ? '异常'
                              : s.need_decision
                                ? '待拍板'
                                : '已完成'}
                        </span>
                        <span className="empf-tm">{rel}</span>
                      </span>
                    </span>
                  </button>
                );
              })
            )}
          </div>

          <div className="empf-side-ft">
            <button
              type="button"
              className="empf-newlink"
              data-testid="emp-focus-side-new-session"
              onClick={() => onLaunchSession(employee)}
            >
              <Plus size={13} strokeWidth={1.8} />
              <span>新建会话</span>
            </button>
          </div>
        </aside>

        {activeSession ? (
          /* key={activeSession.session_id} 保证切换会话彻底隔离请求、定时器与草稿，杜绝跨会话串流 */
          <InlineSessionPane key={activeSession.session_id} session={activeSession} />
        ) : (
          <div className="empf-main">
            <div className="empf-empty-main" data-testid="emp-focus-empty-main">
              <span>当前暂无选中会话</span>
              <button
                type="button"
                className="emp-btn emp-btn-primary"
                onClick={() => onLaunchSession(employee)}
              >
                <Plus size={13} strokeWidth={1.8} />
                给「{employee.title}」发起新会话
              </button>
            </div>
          </div>
        )}
      </div>
    </div>
  );
}
