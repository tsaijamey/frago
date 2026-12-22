/**
 * SessionWorkbenchPage — 会话页的页面壳，三栏布局。
 *
 * 它是 webUI 里**唯一**的会话入口。旧的单栏会话页已经下线，那一页上还值钱的东西
 * （搜索、Timeline、新建会话、复制恢复命令、用量月历）整个搬了进来，其余的按来源筛、
 * 重新扫描、PA 列表、未读徽章、后台保活一并去掉。导航上这一项叫「会话」，
 * `workbench` 只是内部代号，界面上不出现。
 *
 * **左栏只摆今天，Timeline 摆全部。** 今天有过真正回复的会话留在左栏；旧会话要接着用，
 * 进 Timeline 把它捡到今天（见 `useSessionToday`）。这一分工是 2026-10-19 那一轮定的。
 *
 * | 栏 | 本质 | 本次做到哪 |
 * |---|---|---|
 * | 左 | 索引 | 真数据。两家会话都出现 |
 * | 中 | 流 | 真数据。十五种形态无损呈现 |
 * | 右 | 面 | 真数据。旁路 AI 每轮在服务端填，切换会话打断不了它 |
 *
 * 中栏走 `minmax(0, …)`、三栏各自 `min-w-0`。这两条是页面不横向滚的地基——少任何一条，
 * 一条长命令就能把整个版面顶宽。
 */

import {
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  type CSSProperties,
  type PointerEvent as ReactPointerEvent,
} from 'react';
import { AlertTriangle, ChevronLeft, Crosshair, Layers, Loader2, Pencil, RotateCcw, Star } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import EmployeeAvatar from '@/components/employees/EmployeeAvatar';
import EmployeeAvatarModal, {
  type EmployeeAvatarTarget,
} from '@/components/employees/EmployeeAvatarModal';
import { useDataStore } from '@/stores/dataStore';
import SessionRail from './SessionRail';
import { sessionLifecycleOf } from './SessionItem';
import RecordStream from './RecordStream';
import CiteDrawer, { type CiteDrawerTarget } from './CiteDrawer';
import SessionFiles from './SessionFiles';
import { SessionTerminal } from './SessionTerminal';
import FileViewer, { type FileEditSendPayload } from './FileViewer';
import { shortenPathMiddle, withTilde } from './filePaths';
import { marksAboard, quotesAboard, type LocateState } from './StackPanel';
import StackPopover, { type StackPopoverState } from './StackPopover';
import Composer, { blockReason, type ComposerNotice, type ComposerUsage } from './Composer';
import SessionRecipeOverlay, { type SessionRecipeOverlayRecord } from './SessionRecipeOverlay';
import { getSessionSyncEngine } from '@/services/sessionSyncEngine';
import type { RecipeItem } from '@/types/api';
import { squeeze, type BranchExtras, type MarkAnchor } from './SelectionQuote';
import { DecisionCardContext } from './DecisionCard';
import DecisionInboxView from './DecisionInboxView';
import { useDecisionCards } from '@/hooks/useDecisionCards';
import { useDecisionInbox } from '@/hooks/useDecisionInbox';
import NewSessionModal, { type NewSessionDraft } from './NewSessionModal';
import SessionMenu from './SessionMenu';
import SessionTimeline from './SessionTimeline';
import { useSessionPins } from '@/hooks/useSessionPins';
import { useSessionToday, type SessionTodayState } from '@/hooks/useSessionToday';
import {
  expandSessionGroupIds,
  getSessionGroupIds,
  isSessionAlive,
  useWorkbenchLabels,
  useWorkbenchSessions,
  type SessionStatus,
  type WorkbenchSession,
} from '@/hooks/useWorkbenchSessions';
import { trailSettled, useWorkbenchRecords } from '@/hooks/useWorkbenchRecords';
import { useSessionViews } from '@/hooks/useSessionViews';
import { useForYou } from '@/hooks/useForYou';
import { formatClock, formatDuration } from './RecordCard';
import { ForYouChip, resumeCommand, shortAge } from './SessionItem';
import { loadYaml, parseUiComponentOutput, trailingDecision, yamlNow } from '@/utils/decisionBlock';
import { useSessionLaunch } from '@/hooks/useSessionLaunch';
import { useSessionMarks, type WorkbenchMark } from '@/hooks/useSessionMarks';
import { useSessionObserver } from '@/hooks/useSessionObserver';
import { useSessionChildren } from '@/hooks/useSessionChildren';
import { useCallbackInbox } from '@/hooks/useCallbackInbox';
import { useSessionQueue } from '@/hooks/useSessionQueue';
import { checkStalledIntents, submitDecisionCard } from '@/commands/sessionCommands';
import { isHarnessDisabled, isQueueCircuitBreakerBlockReason } from '@/ontology/runtime';
import { createStableWorkbenchNoticeSelector, selectLatestFailedIntent } from '@/selectors/sessionWorkbenchSelectors';
import { usePageStore } from '@/stores/pageStore';
import { useAppStore } from '@/stores/appStore';
import { useSessionLedgerStore } from '@/stores/sessionLedgerStore';
import { resolveComposerNotice } from '@/utils/workbenchNoticeCopy';
import { prefetchEmployeePicker } from '@/hooks/useEmployees';
import {
  fetchPending,
  handoffSession,
  useDisabledHarnesses,
  waitForSession,
} from '@/hooks/useAgentClients';
import {
  closeBranch,
  generateSessionTitle,
  revealSessionPath,
  startBranch,
  updateSessionTitle,
} from '@/api';
import { recipeAppUrl } from '@/api/client';
import { useSessionFiles } from '@/hooks/useSessionFiles';
import { stripTextQuoteBlocks, type ComposerQuoteItem } from '@/utils/textQuoteBlocks';
import { stripWebBridgeContext } from '@/utils/webBridgeContext';

export interface DetailTrackLayout {
  tier: 'wide' | 'medium-wide' | 'narrow';
  gutterL: number;
  gutterR: number;
}

export type HeadLifecyclePill = 'running' | 'abort' | 'wait' | 'done' | null;

/**
 * 复用左栏 `sessionLifecycleOf` 单一状态机计算右栏页头生命周期胶囊：
 * 当主会话自己已收口停在 `awaiting_input`、但名下仍有后台 worker 在跑（`has_running_worker=true`）时，
 * 与左栏卡片保持一致返回 `running`，绝不误标「等待输入 · 需人工介入」。
 */
export function resolveHeadLifecyclePill(params: {
  selected: WorkbenchSession | null;
  sessionRunning: boolean;
  isToolAborted: boolean;
  hasForYou: boolean;
  sending?: boolean;
  agentOnIt?: boolean;
  hasDecisionCard?: boolean;
}): HeadLifecyclePill {
  const {
    selected,
    sessionRunning,
    isToolAborted,
    hasForYou,
    sending = false,
    agentOnIt = false,
    hasDecisionCard = false,
  } = params;
  if (!selected) return null;
  if (sessionRunning) return null;
  const life = sessionLifecycleOf(selected, {
    sending,
    agentOnIt,
    hasDecisionCard,
  });
  if (life.key === 'running') return 'running';
  if (isToolAborted) return 'abort';
  const onto = (selected.lifecycle_state ?? '').toLowerCase();
  if (onto === 'awaiting_input' && !hasForYou) return 'wait';
  if (
    (selected.status === 'done' || onto === 'completed') &&
    onto !== 'error' &&
    onto !== 'awaiting_input' &&
    !hasForYou
  ) {
    return 'done';
  }
  return null;
}

/**
 * 方案 5A 三断点水平对齐轨道计算：
 * - 宽屏（视口 >= 1280 且主栏可用宽度 W >= 1312）：主栏居中不动，右侧外留白 >= 176px 足够外置标签轨；
 * - 中宽屏（1025–1279 或 >= 1280 但 W < 1312）：消息流与 Composer 同步右让位（144 / 176 / 40 / 20）；
 * - 窄屏（<= 1024）：收起文字标签轨，流与 Composer 同步取值（无轨对称 20/14，有缩略轨 40）。
 */
export function computeDetailTrack(params: {
  viewportWidth: number;
  paneWidth: number;
  showMinimap: boolean;
  hasStackGutter: boolean;
}): DetailTrackLayout {
  const { viewportWidth: vw, paneWidth, showMinimap, hasStackGutter } = params;
  if (vw <= 1024) {
    const baseX = vw <= 640 ? 14 : 20;
    return {
      tier: 'narrow',
      gutterL: baseX,
      gutterR: showMinimap ? 40 : baseX,
    };
  }

  // 未完成首帧测量（例如 jsdom 无布局默认 clientWidth=0）时，按视口扣除双侧栏估计主栏宽。
  const effectiveW = paneWidth > 0 ? paneWidth : Math.max(0, vw - 528);

  if (vw >= 1280 && effectiveW >= 1312) {
    return {
      tier: 'wide',
      gutterL: 20,
      gutterR: 20,
    };
  }

  let gutterR = 20;
  if (hasStackGutter) {
    gutterR = vw <= 1279 ? 144 : 176;
  } else if (showMinimap && effectiveW < 1040) {
    gutterR = 40;
  }

  return {
    tier: 'medium-wide',
    gutterL: 20,
    gutterR,
  };
}

/**
 * 起分支之后输入框上方那一行说到哪一步了。只属于起分支的那场会话（`parent`），切走就撤。
 *
 * - starting：请求在路上，或者分支会话的编号还在等认领；
 * - ready：起来了，关联也记上了，给「打开」；
 * - unrecorded：分支起来了，但编号没认到（或关系账没写上），关联没记上；
 * - failed：没起来，换成失败原因。
 */
interface BranchNotice {
  parent: string;
  state: 'starting' | 'ready' | 'unrecorded' | 'failed';
  title?: string;
  child?: string | null;
  reason?: string;
  /** 分支起来了、关联记上了，但这场主线存不了标注（CoreAgent 那一家），原文上不画线。 */
  markNotSaved?: boolean;
}

/** 分支会话里「带回主线」要带走的那一份：切回哪一场、哪一条分支、最后一段回复。 */
interface BringBack {
  parent: string;
  child: string;
  text: string;
}

/**
 * 目录写法照原型：家目录缩成 `~`。服务端给的是绝对路径，这里只做显示层的缩写——首段是
 * `Users` 或 `home` 时把 `/<首段>/<用户名>` 换成 `~`（macOS 与 Linux 的两种家目录写法），
 * 其余路径原样。悬停里仍给完整路径（见 `dirHint`）。
 *
 * 会话文件那几处要用同一套缩写，实现搬去了 `./filePaths`（同一个东西两个地方长得一样），
 * 这里照样转出来，这一页自己的用法与外面的引用都不动。
 */
export const CITE_DRAWER_WIDTH_STORAGE_KEY = 'frago.workbench.citeDrawerWidthPct';
export const CITE_DRAWER_MIN_PCT = 32;
export const CITE_DRAWER_MAX_PCT = 64;
export const CITE_DRAWER_STANDARD_PCT = 46;
export const CITE_DRAWER_WIDE_PCT = 58;
export const CITE_DRAWER_WIDE_THRESHOLD_PCT = 54;
const CITE_DRAWER_MIN_PX = 380;
const STREAM_COL_MIN_PX = 400;

export function readStoredCiteDrawerWidthPct(): number | null {
  if (typeof window === 'undefined') return null;
  try {
    const raw = window.localStorage.getItem(CITE_DRAWER_WIDTH_STORAGE_KEY);
    if (!raw) return null;
    const parsed = Number(raw);
    if (!Number.isFinite(parsed)) return null;
    if (parsed < CITE_DRAWER_MIN_PCT || parsed > CITE_DRAWER_MAX_PCT) return null;
    return Math.round(parsed * 10) / 10;
  } catch {
    return null;
  }
}

export function writeStoredCiteDrawerWidthPct(pct: number | null): void {
  if (typeof window === 'undefined') return;
  try {
    if (pct == null) {
      window.localStorage.removeItem(CITE_DRAWER_WIDTH_STORAGE_KEY);
    } else {
      window.localStorage.setItem(CITE_DRAWER_WIDTH_STORAGE_KEY, String(pct));
    }
  } catch {
    // 忽略隐私模式或受限环境存储异常
  }
}

export function computeResizedCiteDrawerPct(
  splitRect: Pick<DOMRect, 'right' | 'width'>,
  clientX: number
): number | null {
  if (!splitRect.width || splitRect.width <= 0) return null;
  const rawW = splitRect.right - clientX;
  const minW = Math.max(CITE_DRAWER_MIN_PX, splitRect.width * (CITE_DRAWER_MIN_PCT / 100));
  const maxW = Math.min(
    splitRect.width * (CITE_DRAWER_MAX_PCT / 100),
    Math.max(CITE_DRAWER_MIN_PX, splitRect.width - STREAM_COL_MIN_PX)
  );
  const effectiveMin = Math.min(minW, maxW);
  const clampedW = Math.max(effectiveMin, Math.min(maxW, rawW));
  return Math.round((clampedW / splitRect.width) * 1000) / 10;
}

export { shortenPathMiddle, withTilde };

export default function SessionWorkbenchPage() {
  // 选中记在页面导航状态里，切去别的菜单再回来还停在那一场上。
  // `#sessions/inbox` 占用同一个路由槽位，在页面层拆成 `isInboxOpen` 与真正的会话 `selectedId`，
  // 避免任何会话级 hook 去请求 `/workbench/sessions/inbox/...`。
  const routeSessionId = usePageStore((s) => s.workbenchSessionId);
  const isInboxOpen = routeSessionId === 'inbox';
  const selectedId = isInboxOpen ? null : routeSessionId;
  const setWorkbenchSessionId = usePageStore((s) => s.setWorkbenchSessionId);
  const lastSessionIdRef = useRef<string | null>(selectedId);
  useEffect(() => {
    if (selectedId) lastSessionIdRef.current = selectedId;
  }, [selectedId]);
  const pendingWorkbenchLaunch = usePageStore((s) => s.pendingWorkbenchLaunch);
  const consumePendingWorkbenchLaunch = usePageStore((s) => s.consumePendingWorkbenchLaunch);
  const { t, i18n } = useTranslation();
  const { familyLabel } = useWorkbenchLabels();
  const showToast = useAppStore((s) => s.showToast);
  /**
   * 「For you」要会话清单才判得出，清单的「For you N」档又要那份判定——两头互相要。
   * 判定先经一格状态交给清单（晚一拍，15 秒一轮的东西不在乎这一拍）。
   */
  const [isForYou, setIsForYou] = useState<(id: string) => boolean>(() => () => false);
  /**
   * 今天从 timeline 捡回来的会话。左栏的清单按它放行（见 `withinToday`），timeline 浮窗
   * 里那几颗「+ Today」改的也是这一份——两处必须持有同一份状态，否则捡回来的一场要等
   * 下一趟轮询才出现。
   */
  const rawToday = useSessionToday();
  const promotedTodayIds = usePageStore((s) => s.promotedTodayIds);
  const rawPickedToday = useMemo(
    () => new Set([...rawToday.picked, ...promotedTodayIds]),
    [rawToday.picked, promotedTodayIds]
  );
  const sessions = useWorkbenchSessions(isForYou, rawPickedToday, { selectedId });
  const pickedToday = useMemo(
    () => expandSessionGroupIds(sessions.sessions, rawToday.picked),
    [sessions.sessions, rawToday.picked]
  );
  const today = useMemo<SessionTodayState>(
    () => ({
      ...rawToday,
      picked: Array.from(pickedToday),
      isPicked: (sid: string) => pickedToday.has(sid) || rawToday.isPicked(sid),
      toggle: async (sid: string) => {
        const groupIds = getSessionGroupIds(sessions.sessions, sid);
        const pickedInGroup = groupIds.filter((id) => rawPickedToday.has(id));
        if (pickedInGroup.length > 0) {
          for (const id of pickedInGroup) {
            await rawToday.toggle(id);
          }
        } else {
          await rawToday.toggle(sid);
        }
      },
    }),
    [rawToday, pickedToday, rawPickedToday, sessions.sessions]
  );
  const views = useSessionViews();
  const pins = useSessionPins();
  const [timelineOpen, setTimelineOpen] = useState(false);
  const { hasFullHistory, loadingHistory, loadFullHistory } = sessions;
  // 首屏只拉轻量 24h 窗口；用户真正打开时间轴时再按需加载全量历史。
  useEffect(() => {
    if (timelineOpen && !hasFullHistory && !loadingHistory) {
      void loadFullHistory?.();
    }
  }, [timelineOpen, hasFullHistory, loadingHistory, loadFullHistory]);
  /** 顶栏点击数字员工头像或岗位芯片时打开自定义头像弹窗。 */
  const [avatarTarget, setAvatarTarget] = useState<EmployeeAvatarTarget | null>(null);
  /** 中栏是否正在展示内联「新建会话」起始页（替代原模态弹窗）。 */
  const [creatingNew, setCreatingNew] = useState(false);
  /** 启动失败后点「编辑重发」暂存的原始草稿与附件。 */
  const [retryDraft, setRetryDraft] = useState<NewSessionDraft | null>(null);
  useEffect(() => {
    if (routeSessionId) setCreatingNew(false);
  }, [routeSessionId]);
  // 工作台首屏挂载空闲期静默预热员工轻视图（GET /api/employees?view=picker），
  // 让首次点击「新建会话」直接命中全局内存缓存 0ms 出员工页。
  useEffect(() => {
    if (useDataStore.getState().employeesLoaded) return;
    let cancelled = false;
    const run = () => {
      if (cancelled || useDataStore.getState().employeesLoaded) return;
      void prefetchEmployeePicker();
    };
    const w = window as Window & {
      requestIdleCallback?: (cb: () => void, opts?: { timeout: number }) => number;
      cancelIdleCallback?: (id: number) => void;
    };
    if (typeof w.requestIdleCallback === 'function') {
      const idleId = w.requestIdleCallback(run, { timeout: 1200 });
      return () => {
        cancelled = true;
        w.cancelIdleCallback?.(idleId);
      };
    }
    const timerId = window.setTimeout(run, 250);
    return () => {
      cancelled = true;
      window.clearTimeout(timerId);
    };
  }, []);
  /** 刚复制了哪一场的续接命令：页头「…」菜单里那一项换成勾选，1.5 秒后复原。 */
  const [copiedId, setCopiedId] = useState<string | null>(null);
  const handleCopy = useCallback(
    async (session: WorkbenchSession) => {
      const cmd = resumeCommand(session);
      // 这一家没有续接命令（CoreAgent）。按钮本来就不长出来，这里再拦一道：
      // 拦不住的话剪贴板里会落进一句 "null"。
      if (!cmd) return;
      try {
        await navigator.clipboard.writeText(cmd);
        setCopiedId(session.session_id);
        showToast(t('workbench.rail.copied'), 'success');
        setTimeout(() => setCopiedId((cur) => (cur === session.session_id ? null : cur)), 1500);
      } catch {
        showToast(t('workbench.rail.copyFailed'), 'error');
      }
    },
    [showToast, t]
  );
  /**
   * 选中那场最后一条 agent 回复末尾留了一张合法的「要人拍板」卡片：左栏那一条的预览换成
   * 卡片的问题（第五轮起不再加重）。解析与校验用 decision-cards 那边的同一个函数，这里不另写。
   * 区块写坏的不换（`result.ok` 为假）。只判选中那一场——别的会话手上没有记录。
   */
  const [yamlReady, setYamlReady] = useState(() => yamlNow() !== null);
  useEffect(() => {
    if (yamlReady) return;
    let alive = true;
    void loadYaml().then(() => alive && setYamlReady(true));
    return () => {
      alive = false;
    };
  }, [yamlReady]);
  const [cardQuestion, setCardQuestion] = useState<{ sid: string; question: string } | null>(null);
  const decisionCardOf = useCallback(
    (sid: string) => (cardQuestion && cardQuestion.sid === sid ? cardQuestion.question : null),
    [cardQuestion]
  );
  const callbackSessionIds = useMemo(
    () =>
      new Set(
        sessions.sessions
          .filter((s) => s.callback_queued === true || (s.callback_inbox?.count ?? 0) > 0)
          .map((s) => s.session_id)
      ),
    [sessions.sessions]
  );
  const forYou = useForYou(sessions.sessions, views.viewedAt, decisionCardOf);
  useEffect(() => {
    setIsForYou(() => (id: string) => forYou.infoOf(id) !== null);
  }, [forYou]);
  const inbox = useDecisionInbox({
    onMutated: (item) => {
      if (item.source === 'session') {
        void sessions.reload();
        forYou.refresh();
      }
    },
  });
  const selected = sessions.sessions.find((s) => s.session_id === selectedId) ?? null;
  // 开在 tmux 里：会话清单的 `in_tmux`（只按名字对），或 tmux 清单认得出它且客户端仍存活。
  // 已退出的空壳终端（`client_alive === false`，仅留在 `forYou.rows` 供清理弹窗用）不算有活跃终端。
  const selectedInTmux =
    selected !== null &&
    (selected.in_tmux === true ||
      forYou.rows.some(
        (r) => r.session_id === selected.session_id && r.client_alive !== false
      ));
  // 这一场还活着（比开在 tmux 里宽一格，含 CoreAgent 的常驻进程）→ 让中栏自己活起来：
  // 文件一动服务端就推增量，轮询只是断连时的兜底。**不活着的只在点开时取一次**（主人
  // 09-30 定）。从前这里用的是 `selectedInTmux`，而 CoreAgent 不跑在 tmux 里、被判成死的，
  // 于是它这一场推送不建、轮询又自己关掉，页面永久停在发出那句话的那一刻。
  const selectedAlive =
    selected !== null &&
    (isSessionAlive(selected) || forYou.rows.some((r) => r.session_id === selected.session_id));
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
    deliveredAt,
    trails,
  } = useWorkbenchRecords(selectedId, { live: selectedAlive });

  useEffect(() => {
    if (!selectedId || recordsSessionId !== selectedId) {
      setCardQuestion(null);
      return;
    }
    let seenLastAgentSay = false;
    let foundQuestion: string | null = null;
    for (let i = records.length - 1; i >= 0; i -= 1) {
      const r = records[i];
      if (r.agent_path.length) continue;
      if (r.kind === 'user.say') break;
      if (r.kind === 'agent.say' && !seenLastAgentSay) {
        seenLastAgentSay = true;
        const text = typeof r.payload.text === 'string' ? r.payload.text : '';
        if (yamlReady) {
          const card = text ? trailingDecision(text) : null;
          if (card && card.result.ok) {
            foundQuestion = card.result.block.question;
            break;
          }
        }
        const uiCard = text ? parseUiComponentOutput(text) : null;
        if (uiCard && uiCard.ok) {
          foundQuestion = uiCard.block.question;
          break;
        }
      }
      if (r.kind === 'tool.result' && r.payload.status !== 'error') {
        const body = typeof r.payload.body === 'string' ? r.payload.body : '';
        const uiCard = body ? parseUiComponentOutput(body) : null;
        if (uiCard && uiCard.ok) {
          foundQuestion = uiCard.block.question;
          break;
        }
      }
    }
    setCardQuestion(foundQuestion ? { sid: selectedId, question: foundQuestion } : null);
  }, [records, recordsSessionId, selectedId, yamlReady]);

  /** 输入区「Show」或异常中断「定位中断点」要把记录流滚到的那一条。 */
  const [scrollTarget, setScrollTarget] = useState<{ recordId: string; at: number } | null>(null);
  const [abortLocateSeq, setAbortLocateSeq] = useState(0);
  useEffect(() => {
    setScrollTarget(null);
    setAbortLocateSeq(0);
  }, [selectedId]);

  /**
   * 页头第二行与左栏跟着这一句话本地先变，不等清单那 15 秒一刷：
   * 「Sending your message」→「● Agent on it · 41 s」→「Answered 13:05:38」。
   * 这一场挂着 For you 时前面加「For you ·」，没有进行中的话就是「For you · waiting 44 min」。
   */
  const latestTrail = useMemo(() => {
    for (let i = trails.length - 1; i >= 0; i -= 1) if (!trails[i].expired) return trails[i];
    return null;
  }, [trails]);
  const inFlight = latestTrail !== null && !trailSettled(latestTrail);
  const sessionRunning = Boolean(selected?.status === 'running' || awaitingAgent || inFlight);
  const sessionQueue = useSessionQueue(selectedId, {
    records,
    recordsSessionId,
    running: sessionRunning,
    onInjected: () => {
      void reload();
      void sessions.reload();
    },
  });
  const callbackInbox = useCallbackInbox(selectedId, selected?.callback_inbox);
  const callbackHolding =
    callbackInbox.inbox.blocked_reason === 'blocked_by_card' ||
    sessionQueue.blockedByCard ||
    Boolean(cardQuestion && cardQuestion.sid === selectedId);
  const sendingId =
    selectedId && outbound.some((m) => m.state === 'sent') ? selectedId : null;
  const busyId = selectedId && inFlight ? selectedId : null;
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    if (!inFlight) return;
    setNow(Date.now());
    const id = setInterval(() => setNow(Date.now()), 1_000);
    return () => clearInterval(id);
  }, [inFlight]);
  const selectedForYou = selectedId ? forYou.infoOf(selectedId) : null;
  const abortedToolInfo = useMemo<{ id: string; name: string } | null>(() => {
    if (!selectedId || recordsSessionId !== selectedId || records.length === 0) return null;
    const completedCallIds = new Set<string>();
    for (const r of records) {
      if (r.kind === 'tool.result' && !r.agent_path.length) {
        const cid = typeof r.payload.call_id === 'string' ? r.payload.call_id : '';
        if (cid) completedCallIds.add(cid);
      }
    }
    for (let i = records.length - 1; i >= 0; i -= 1) {
      const r = records[i];
      if (r.agent_path.length > 0) continue;
      if (r.kind === 'agent.say' && typeof r.payload.text === 'string' && r.payload.text.trim()) {
        // 已有最新正式回答时即停止倒查，绝不越过正式回答把更早轮次未配对的历史工具名错填到红条里
        return null;
      }
      if (r.kind === 'tool.call') {
        const cid = typeof r.payload.call_id === 'string' ? r.payload.call_id : '';
        if (!cid || !completedCallIds.has(cid)) {
          const name = typeof r.payload.tool_name === 'string' ? r.payload.tool_name : '';
          return { id: r.id, name };
        }
      }
    }
    return null;
  }, [records, recordsSessionId, selectedId]);

  const hasRunningWorker = Boolean(selected?.has_running_worker);
  const isToolAborted = Boolean(
    selected &&
      !sessionRunning &&
      !hasRunningWorker &&
      (selected.tool_aborted === true ||
        (selected.lifecycle_state === 'error' &&
          selected.status !== 'done' &&
          abortedToolInfo !== null))
  );

  const headLifecyclePill = useMemo<'running' | 'abort' | 'wait' | 'done' | null>(
    () =>
      resolveHeadLifecyclePill({
        selected,
        sessionRunning,
        isToolAborted,
        hasForYou: Boolean(selectedForYou),
        sending: Boolean(sendingId && selected && sendingId === selected.session_id),
        agentOnIt: Boolean(busyId && selected && busyId === selected.session_id),
        hasDecisionCard: Boolean(cardQuestion && selected && cardQuestion.sid === selected.session_id),
      }),
    [selected, sessionRunning, isToolAborted, selectedForYou, sendingId, busyId, cardQuestion]
  );

  const handleLocateAbort = useCallback(() => {
    setAbortLocateSeq((n) => n + 1);
    if (abortedToolInfo?.id) {
      setScrollTarget({ recordId: abortedToolInfo.id, at: Date.now() });
    }
  }, [abortedToolInfo?.id]);

  const handleResumeFromAbort = useCallback(() => {
    if (!selectedId) return;
    const draft = abortedToolInfo?.name
      ? t('workbench.abort.resumeDraft', { tool: abortedToolInfo.name })
      : t('workbench.abort.resumeDraftGeneric');
    useSessionLedgerStore.getState().queueDraftPrefill(selectedId, draft, 'replace');
    document.querySelector<HTMLTextAreaElement>('[data-testid="composer-input"]')?.focus();
    showToast(t('workbench.abort.resumeReady'), 'info');
  }, [selectedId, abortedToolInfo?.name, showToast, t]);

  const headStatus = useMemo(() => {
    // 原型里这一串是「For you 标签 + 正文」：标签单独一枚（见下面渲染），正文只说 waiting / answered，
    // 不再把「For you ·」写进文字里。
    const forYou = Boolean(selectedForYou);
    if (latestTrail && inFlight) {
      const landed =
        latestTrail.steps.in_the_session !== undefined || latestTrail.steps.queued !== undefined;
      if (!landed) return { live: false, forYou: false, text: t('workbench.page.sending') };
      const since = latestTrail.steps.on_its_way ?? now;
      return {
        live: true,
        forYou: false,
        text: t('workbench.page.agentOnIt', { duration: formatDuration(Math.max(0, now - since)) }),
      };
    }
    const answered = latestTrail?.steps.answered;
    if (answered !== undefined && !(selectedForYou && selectedForYou.waitingSince > answered + 5_000)) {
      return {
        live: false,
        forYou,
        text: forYou
          ? t('workbench.page.answeredAt', { time: formatClock(answered) })
          : t('workbench.page.answeredAtStart', { time: formatClock(answered) }),
      };
    }
    if (selectedForYou) {
      return {
        live: false,
        forYou: true,
        text: t('workbench.page.waiting', { age: shortAge(selectedForYou.waitingSince, now) }),
      };
    }
    return null;
  }, [latestTrail, inFlight, now, selectedForYou, t]);

  /**
   * 这场会话的标注：引用过、暂存过的那些文字。存在服务端的会话备份目录里，记录流按它
   * 着色，右栏下半按它列暂存。
   */
  const marks = useSessionMarks(selectedId);
  const observer = useSessionObserver(selectedId);
  const sessionChildren = useSessionChildren(selectedId, { live: selectedAlive });
  const marksRef = useRef<WorkbenchMark[]>(marks.marks);
  marksRef.current = marks.marks;

  /**
   * 暂存条目是否已填入当前草稿箱（由 Composer 上报的 `quotes[].sourceMarkId` 双向同步）：
   * 填入输入框即刻亮起「已入草稿」状态，从输入框删除或从浮层「移出草稿」即刻回退为待处理；
   * 发出成功（落进会话或进队列）且发出原文中仍带着对应引用时，才永久标为已用过。
   */
  const [composerQuotes, setComposerQuotes] = useState<ComposerQuoteItem[]>([]);
  const inDraftMarkIds = useMemo(() => {
    const ids = new Set<string>();
    for (const q of composerQuotes) {
      if (q.sourceMarkId) ids.add(q.sourceMarkId);
    }
    return ids;
  }, [composerQuotes]);
  const inDraftMarkIdsRef = useRef<ReadonlySet<string>>(inDraftMarkIds);
  inDraftMarkIdsRef.current = inDraftMarkIds;

  const [removeQuoteByMarkId, setRemoveQuoteByMarkId] = useState<{
    markId: string;
    note?: string;
    at: number;
  } | null>(null);
  const removeQuoteSeq = useRef(0);

  const [stackPopover, setStackPopover] = useState<StackPopoverState | null>(null);
  const [streamView, setStreamView] = useState<{
    nonRail: boolean;
    showMinimap: boolean;
    hasStackGutter: boolean;
  }>({
    nonRail: true,
    showMinimap: false,
    hasStackGutter: false,
  });
  const streamNonRail = streamView.nonRail;
  const [streamSbw, setStreamSbw] = useState(0);
  const splitBodyRef = useRef<HTMLDivElement>(null);
  const streamColRef = useRef<HTMLDivElement>(null);
  const [citeDrawer, setCiteDrawer] = useState<CiteDrawerTarget | null>(null);
  const [citeDrawerWidthPct, setCiteDrawerWidthPct] = useState<number | null>(() =>
    readStoredCiteDrawerWidthPct()
  );
  const [isResizingCite, setIsResizingCite] = useState(false);
  const citeResizeCleanupRef = useRef<(() => void) | null>(null);
  const citePeekSeq = useRef(0);
  const [citePeekRequest, setCitePeekRequest] = useState<{
    sessionId: string;
    path: string;
    line?: string;
    scope?: 'touched' | 'cited';
    at: number;
  } | null>(null);
  const hasCiteDrawer = Boolean(citeDrawer && selectedId && !creatingNew && !isInboxOpen);
  const isCiteDrawerWide =
    citeDrawerWidthPct != null && citeDrawerWidthPct >= CITE_DRAWER_WIDE_THRESHOLD_PCT;

  useEffect(() => {
    setCiteDrawer(null);
    setCitePeekRequest(null);
  }, [selectedId, creatingNew, isInboxOpen]);

  useEffect(
    () => () => {
      citeResizeCleanupRef.current?.();
      citeResizeCleanupRef.current = null;
    },
    []
  );

  const handleToggleCiteWide = useCallback(() => {
    setCiteDrawerWidthPct((prev) => {
      const next =
        prev != null && prev >= CITE_DRAWER_WIDE_THRESHOLD_PCT
          ? CITE_DRAWER_STANDARD_PCT
          : CITE_DRAWER_WIDE_PCT;
      writeStoredCiteDrawerWidthPct(next);
      return next;
    });
  }, []);

  const handleResetCiteWidth = useCallback(() => {
    setCiteDrawerWidthPct(null);
    writeStoredCiteDrawerWidthPct(null);
  }, []);

  const handleCiteResizeStart = useCallback((ev: ReactPointerEvent<HTMLDivElement>) => {
    if (ev.button !== 0) return;
    ev.preventDefault();
    const splitEl = splitBodyRef.current;
    if (!splitEl) return;
    citeResizeCleanupRef.current?.();
    setIsResizingCite(true);
    let latestPct: number | null = null;
    const onMove = (moveEvent: PointerEvent) => {
      const rect = splitEl.getBoundingClientRect();
      const pct = computeResizedCiteDrawerPct(rect, moveEvent.clientX);
      if (pct == null) return;
      latestPct = pct;
      setCiteDrawerWidthPct(pct);
    };
    const cleanup = () => {
      setIsResizingCite(false);
      window.removeEventListener('pointermove', onMove);
      window.removeEventListener('pointerup', onUp);
      window.removeEventListener('pointercancel', onUp);
      citeResizeCleanupRef.current = null;
    };
    const onUp = () => {
      cleanup();
      if (latestPct != null) {
        writeStoredCiteDrawerWidthPct(latestPct);
      }
    };
    citeResizeCleanupRef.current = cleanup;
    window.addEventListener('pointermove', onMove);
    window.addEventListener('pointerup', onUp);
    window.addEventListener('pointercancel', onUp);
  }, []);

  const [paneWidth, setPaneWidth] = useState(0);
  const [viewportWidth, setViewportWidth] = useState(() =>
    typeof window !== 'undefined' ? window.innerWidth : 1280
  );
  const [isNarrowViewport, setIsNarrowViewport] = useState(() =>
    typeof window !== 'undefined' && typeof window.matchMedia === 'function'
      ? window.matchMedia('(max-width: 1024px)').matches
      : false
  );
  useEffect(() => {
    if (typeof window === 'undefined') return undefined;
    const hasMq = typeof window.matchMedia === 'function';
    const mqNarrow = hasMq ? window.matchMedia('(max-width: 1024px)') : null;
    const mqMid = hasMq ? window.matchMedia('(max-width: 1279px)') : null;
    const mqPhone = hasMq ? window.matchMedia('(max-width: 640px)') : null;
    const sync = () => {
      setViewportWidth(window.innerWidth);
      if (mqNarrow) setIsNarrowViewport(mqNarrow.matches);
    };
    sync();
    window.addEventListener('resize', sync);
    mqNarrow?.addEventListener?.('change', sync);
    mqMid?.addEventListener?.('change', sync);
    mqPhone?.addEventListener?.('change', sync);
    return () => {
      window.removeEventListener('resize', sync);
      mqNarrow?.removeEventListener?.('change', sync);
      mqMid?.removeEventListener?.('change', sync);
      mqPhone?.removeEventListener?.('change', sync);
    };
  }, []);
  useLayoutEffect(() => {
    const el = streamColRef.current;
    if (!el) return undefined;
    const syncWidth = () => {
      const next = el.clientWidth;
      setPaneWidth((prev) => (prev === next ? prev : next));
    };
    syncWidth();
    if (typeof ResizeObserver !== 'function') return undefined;
    const ro = new ResizeObserver(syncWidth);
    ro.observe(el);
    return () => ro.disconnect();
  }, [creatingNew, isInboxOpen]);

  const detailTrack = useMemo(
    () =>
      computeDetailTrack({
        viewportWidth,
        paneWidth,
        showMinimap: streamView.showMinimap,
        hasStackGutter: streamView.hasStackGutter,
      }),
    [viewportWidth, paneWidth, streamView.showMinimap, streamView.hasStackGutter]
  );

  const mainPaneTrackStyle = useMemo(
    () =>
      ({
        '--detail-gutter-l': `${detailTrack.gutterL}px`,
        '--detail-gutter-r': `${detailTrack.gutterR}px`,
        '--stream-sbw': `${streamSbw}px`,
      }) as CSSProperties,
    [detailTrack.gutterL, detailTrack.gutterR, streamSbw]
  );

  const [undoDeleteToast, setUndoDeleteToast] = useState<{
    mark: WorkbenchMark;
    index: number;
  } | null>(null);
  const undoTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  useEffect(
    () => () => {
      if (undoTimerRef.current) clearTimeout(undoTimerRef.current);
    },
    []
  );

  /**
   * 信封编号 → 这一单是哪一场发的、带出去了哪几条暂存。接口回来成功才标用过，失败退回
   * 待发出。换会话**不清**这份：接口要等整整一轮才回来，人发完就切去别处是常事，回来时
   * 照样要把那一场的那几条标上。
   */
  const riding = useRef(new Map<string, { sid: string; ids: string[] }>());
  // 换会话清掉当前输入区的草稿同步态与浮层：上一场的暂存只在上一场有效。
  useEffect(() => {
    setComposerQuotes([]);
    setRemoveQuoteByMarkId(null);
    setStackPopover(null);
    setUndoDeleteToast(null);
    if (undoTimerRef.current) {
      clearTimeout(undoTimerRef.current);
      undoTimerRef.current = null;
    }
  }, [selectedId]);

  /**
   * 引用的留痕时机与暂存「用过了」同一个道理：点「引用」只把原文填进输入框，那一刻
   * **不**记标注——填进去之后删掉、改写、或者干脆没发，那段话就没被回应过，涂上「回应过
   * 了」的底色是在说假话，而且刷新也撤不掉。点了只记成待发出（只在内存里）；这场会话发出
   * 成功、发出去的那句话里还带着那段原文，才落成引用标注。
   */
  const [pendingQuotes, setPendingQuotes] = useState<MarkAnchor[]>([]);
  const pendingQuotesRef = useRef<MarkAnchor[]>([]);
  pendingQuotesRef.current = pendingQuotes;
  /** 信封编号 → 这一单是哪一场发的、带出去了哪几段引用。与 `riding` 同一个道理。 */
  const ridingQuotes = useRef(new Map<string, { sid: string; anchors: MarkAnchor[] }>());
  useEffect(() => setPendingQuotes([]), [selectedId]);

  /** 这一单带出去的引用落成标注。同一单只落一次——见下面 `landOutbound`。 */
  const { addMarks, markUsed } = marks;
  const landQuotes = useCallback(
    (outboundId: string) => {
      const quoted = ridingQuotes.current.get(outboundId);
      if (!quoted) return;
      ridingQuotes.current.delete(outboundId);
      addMarks(
        quoted.anchors.map((a) => ({ kind: 'quote' as const, ...a })),
        quoted.sid
      );
    },
    [addMarks]
  );

  /**
   * 带回主线那一份（见下面 `bringBack`）：切过去之前先记在这里，到了原会话再填进输入框；
   * 填进去之后转成「待收口」，那一句发出成功才收口。
   */
  const bringBackRef = useRef<BringBack | null>(null);
  const [pendingClose, setPendingClose] = useState<BringBack | null>(null);
  const pendingCloseRef = useRef<BringBack | null>(null);
  pendingCloseRef.current = pendingClose;
  /** 信封编号 → 这一单发出成功后要收口的那条分支。与暂存的 `riding` 同一个道理。 */
  const ridingBranch = useRef(new Map<string, BringBack>());

  /**
   * 原位保留哪一场：人在选中的那张卡上发出了消息。切到别的会话那一刻放开，它回到该在的
   * 位置（见 `SessionRail` 的 `HeldSlot`）。
   */
  const [holdId, setHoldId] = useState<string | null>(null);
  useEffect(() => setHoldId(null), [selectedId]);

  /**
   * 发出那一刻这一场离开 For you——这是它唯一由人触发的出口。左栏那张卡原位不动，状态行
   * 换成 Sending → Agent on it，切走才归位。
   */
  const registerRidingForIntent = useCallback(
    (id: string, text: string) => {
      if (!selectedId) return;
      forYou.suppress(selectedId);
      setHoldId(selectedId);
      const aboard = marksAboard(text, Array.from(inDraftMarkIdsRef.current), marksRef.current);
      if (aboard.length) {
        riding.current.set(id, { sid: selectedId, ids: aboard });
      }
      const quoted = quotesAboard(text, pendingQuotesRef.current);
      if (quoted.length) {
        ridingQuotes.current.set(id, { sid: selectedId, anchors: quoted });
        setPendingQuotes((prev) => prev.filter((q) => !quoted.includes(q)));
      }
      const back = pendingCloseRef.current;
      if (back && back.parent === selectedId && squeeze(text).includes(squeeze(back.text))) {
        ridingBranch.current.set(id, back);
        setPendingClose(null);
      }
    },
    [selectedId, forYou]
  );

  const onSendStart = useCallback(() => {
    if (selectedId) {
      forYou.suppress(selectedId);
      setHoldId(selectedId);
    }
    return undefined;
  }, [selectedId, forYou]);

  const onSendFailed = useCallback(
    (outboundId?: string) => {
      if (outboundId) {
        riding.current.delete(outboundId);
      }
      const quoted = outboundId ? ridingQuotes.current.get(outboundId) : undefined;
      if (outboundId && quoted) {
        ridingQuotes.current.delete(outboundId);
        if (quoted.sid === selectedId) {
          setPendingQuotes((prev) => [...prev, ...quoted.anchors.filter((q) => !prev.includes(q))]);
        }
      }
      const back = outboundId ? ridingBranch.current.get(outboundId) : undefined;
      if (outboundId && back) {
        ridingBranch.current.delete(outboundId);
        if (back.parent === selectedId) setPendingClose(back);
      }
    },
    [selectedId]
  );

  const cards = useDecisionCards({
    sessionId: selectedId,
    records: recordsSessionId === selectedId ? records : [],
    blockedReason: blockReason(selectedId),
    queuedItems: sessionQueue.items,
    directSubmit: true,
    onSendStart,
    onSendFailed,
    onAnswerSubmitted: () => {
      void reload();
      void sessions.reload();
    },
  });

  /**
   * 人从记录流里引过来的那段话，等着落进输入框。
   *
   * 编号用自增的次数而不是时间：同一段话连引两次，时间戳可能一模一样，输入区会以为
   * 是同一件事而把第二次吃掉。
   */
  const [quote, setQuote] = useState<{
    text: string;
    note?: string;
    sourceMarkId?: string;
    at: number;
  } | null>(null);
  const quoteSeq = useRef(0);
  // 换会话把没落地的引用收掉——那段话是从上一场的记录里圈的。
  useEffect(() => setQuote(null), [selectedId]);

  /** FileViewer 里打包过来的文档批注 prompt，等着填入输入框。 */
  const [packedPrompt, setPackedPrompt] = useState<{
    text: string;
    count: number;
    tracePath: string;
    at: number;
  } | null>(null);
  const packedSeq = useRef(0);
  useEffect(() => setPackedPrompt(null), [selectedId]);

  /** FileViewer Edit 模式直接发送到对话区的文件修改通知。 */
  const [directSend, setDirectSend] = useState<{ text: string; at: number } | null>(null);
  const directSendSeq = useRef(0);
  useEffect(() => setDirectSend(null), [selectedId]);

  /**
   * 阶段 2 · 会话内留背影保活配方浮层表（纯 L1 会话作用域瞬态，按 sessionId 严格隔离）：
   * - 切会话时原会话浮层保活隐藏不卸载；
   * - 点外露背影或顶栏收起钮置 minimized=true，顶栏露出「回到配方」轻胶囊一键还原；
   * - 点关闭钮才从表里移除真正卸载。
   */
  const [overlaysBySession, setOverlaysBySession] = useState<
    Record<string, SessionRecipeOverlayRecord>
  >({});

  const openSessionRecipeOverlay = useCallback(
    (
      targetSessionId: string,
      recipe: { name: string; title?: string | null; slot?: string | null; resourceId?: string }
    ) => {
      const sid = targetSessionId.trim();
      const name = recipe.name.trim();
      if (!sid || !name) return;
      const slot = (recipe.slot || 'default').trim() || 'default';
      setOverlaysBySession((prev) => ({
        ...prev,
        [sid]: {
          sessionId: sid,
          recipeName: name,
          recipeTitle: recipe.title ?? prev[sid]?.recipeTitle ?? null,
          slot,
          resourceId: recipe.resourceId,
          minimized: false,
          openedAt: Date.now(),
        },
      }));
    },
    []
  );

  const minimizeSessionRecipeOverlay = useCallback((targetSessionId: string) => {
    setOverlaysBySession((prev) => {
      const cur = prev[targetSessionId];
      if (!cur || cur.minimized) return prev;
      return { ...prev, [targetSessionId]: { ...cur, minimized: true } };
    });
  }, []);

  const restoreSessionRecipeOverlay = useCallback((targetSessionId: string) => {
    setOverlaysBySession((prev) => {
      const cur = prev[targetSessionId];
      if (!cur || !cur.minimized) return prev;
      return { ...prev, [targetSessionId]: { ...cur, minimized: false } };
    });
  }, []);

  const closeSessionRecipeOverlay = useCallback((targetSessionId: string) => {
    setOverlaysBySession((prev) => {
      if (!(targetSessionId in prev)) return prev;
      const next = { ...prev };
      delete next[targetSessionId];
      return next;
    });
  }, []);

  const handleComposerOpenRecipeOverlay = useCallback(
    (recipe: RecipeItem) => {
      if (!selectedId) return;
      const titles = recipe.title || {};
      const lang = (i18n.language || '').toLowerCase();
      const title = lang.startsWith('zh')
        ? titles['zh-CN'] || titles.zh || titles.en || null
        : titles.en || titles['zh-CN'] || titles.zh || null;
      openSessionRecipeOverlay(selectedId, {
        name: recipe.name,
        title,
        slot: 'default',
      });
    },
    [selectedId, i18n.language, openSessionRecipeOverlay]
  );

  const handleUpgradeOverlayToDesktop = useCallback((recipeName: string, slot: string) => {
    const path = recipeAppUrl(recipeName, slot === 'default' ? null : slot);
    const fullUrl =
      typeof window !== 'undefined' && path.startsWith('/')
        ? `${window.location.origin}${path}`
        : path;
    const pageStore = usePageStore.getState();
    pageStore.setPendingDesktopUrl(fullUrl);
    pageStore.switchPage('desktop');
  }, []);

  // 订阅 L2 全局同步引擎的 RECIPE_APP_OPEN：携带 source_session_id 时原位拉起该会话留背影浮层
  useEffect(() => {
    const engine = getSessionSyncEngine();
    return engine.onRecipeAppOpen((ev) => {
      if (!ev.sourceSessionId) return false;
      const targetSid = ev.sourceSessionId;
      const recipesList = useDataStore.getState().recipes;
      const matched = recipesList.find((r) => r.name === ev.name);
      const titles = matched?.title || {};
      const lang = (i18n.language || '').toLowerCase();
      const title = lang.startsWith('zh')
        ? titles['zh-CN'] || titles.zh || titles.en || null
        : titles.en || titles['zh-CN'] || titles.zh || null;
      openSessionRecipeOverlay(targetSid, {
        name: ev.name,
        title,
        slot: ev.slot,
        resourceId: ev.resourceId,
      });
      return true;
    });
  }, [i18n.language, openSessionRecipeOverlay]);

  const activeSessionOverlay = selectedId ? overlaysBySession[selectedId] ?? null : null;

  /** 暂存条目「填入输入框」：带 sourceMarkId 落进 Composer 草稿，并自动关闭单条浮层。 */
  const fillFromStack = useCallback((mark: WorkbenchMark) => {
    setQuote({
      text: mark.text,
      note: mark.note,
      sourceMarkId: mark.id,
      at: (quoteSeq.current += 1),
    });
    setStackPopover(null);
    requestAnimationFrame(() => {
      const ta = document.querySelector<HTMLTextAreaElement>('[data-testid="composer-input"]');
      if (ta) {
        ta.focus();
      }
    });
  }, []);

  /** 从 Composer 草稿箱撤回某条暂存引用，保持暂存条目在轨道上退回「待使用」。 */
  const removeFromDraft = useCallback((mark: WorkbenchMark) => {
    setRemoveQuoteByMarkId({
      markId: mark.id,
      note: mark.note,
      at: (removeQuoteSeq.current += 1),
    });
  }, []);

  /** 删除暂存条目并提供 4 秒底部居中撤销条。 */
  const deleteStackWithUndo = useCallback(
    (mark: WorkbenchMark) => {
      const idx = marksRef.current.findIndex((m) => m.id === mark.id);
      marks.remove(mark.id);
      if (inDraftMarkIdsRef.current.has(mark.id)) {
        removeFromDraft(mark);
      }
      if (undoTimerRef.current) clearTimeout(undoTimerRef.current);
      setUndoDeleteToast({ mark, index: idx >= 0 ? idx : marksRef.current.length });
      undoTimerRef.current = setTimeout(() => {
        undoTimerRef.current = null;
        setUndoDeleteToast(null);
      }, 4000);
    },
    [marks, removeFromDraft]
  );

  const undoDeleteStack = useCallback(() => {
    if (!undoDeleteToast) return;
    if (undoTimerRef.current) {
      clearTimeout(undoTimerRef.current);
      undoTimerRef.current = null;
    }
    marks.restoreMark?.(undoDeleteToast.mark, undoDeleteToast.index);
    setUndoDeleteToast(null);
  }, [marks, undoDeleteToast]);

  const closeStackPopover = useCallback((opts?: { restoreFocus?: boolean }) => {
    setStackPopover((prev) => {
      if (opts?.restoreFocus && prev?.triggerEl && typeof prev.triggerEl.focus === 'function') {
        requestAnimationFrame(() => prev.triggerEl?.focus());
      }
      return null;
    });
  }, []);

  const handleStreamViewChange = useCallback(
    (view: { nonRail: boolean; showMinimap: boolean; hasStackGutter: boolean }) => {
      setStreamView((prev) =>
        prev.nonRail === view.nonRail &&
        prev.showMinimap === view.showMinimap &&
        prev.hasStackGutter === view.hasStackGutter
          ? prev
          : view
      );
    },
    []
  );

  const handleOpenStackSummaryFromComposer = useCallback((triggerEl: HTMLElement) => {
    const r = triggerEl.getBoundingClientRect();
    setStackPopover({
      mode: 'summary',
      anchorRect: { top: r.top, left: r.left, right: r.right, bottom: r.bottom },
      triggerEl,
      placement: 'above-left',
    });
  }, []);

  /**
   * 暂存列表「点原文」：让记录流滚回那段文字。原处还没加载就往前翻页找，找到之前条目上
   * 写「正在往前找」，翻到开头也找不到就写「没找到原处」，NEVER 跳去别的地方。
   */
  const [locateTarget, setLocateTarget] = useState<{ mark: WorkbenchMark; at: number } | null>(null);
  const [locateState, setLocateState] = useState<Record<string, LocateState>>({});
  useEffect(() => {
    setLocateTarget(null);
    setLocateState({});
  }, [selectedId]);
  const onLocateResult = useCallback((id: string, result: LocateState | 'found') => {
    setLocateState((prev) => {
      const next = { ...prev };
      if (result === 'found') delete next[id];
      else next[id] = result;
      return next;
    });
  }, []);

  /**
   * 新建那一场从「点了创建」到「界面上真的有它」之间的那段路。
   *
   * 从前这段路上什么都没有：对话框一关，人要盯着一片空白等将近十秒。现在它有两个去处——
   * 左栏清单上方一行，中栏一块启动面板，两处说的是同一件事的同一档。
   *
   * 接过来那一刻先把中栏腾空（`setWorkbenchSessionId(null)`），启动面板才占得住位置；编号一到
   * 就切进那一场，但**人这中间自己挑了别的会话就不抢**——他已经改看别处了。
   */
  const { launch, begin, dismiss } = useSessionLaunch({
    sessions: sessions.sessions,
    reload: sessions.reload,
    onReady: (sid) => {
      if (usePageStore.getState().workbenchSessionId === null) setWorkbenchSessionId(sid);
    },
    recordsSessionId,
    recordCount: records.length,
  });

  useEffect(() => {
    if (!pendingWorkbenchLaunch) return;
    const next = consumePendingWorkbenchLaunch();
    if (!next) return;
    setCreatingNew(false);
    setWorkbenchSessionId(next.launch.session_id ?? null);
    begin(next.launch, next.text);
  }, [pendingWorkbenchLaunch, consumePendingWorkbenchLaunch, setWorkbenchSessionId, begin]);

  // 中栏此刻该让给启动面板：正在起，而且人没有把中栏切到别的会话上去。
  const showLaunch = Boolean(launch) && (selectedId === null || selectedId === launch?.sessionId);

  /**
   * 这场此刻的读数：现在哪一匹模型、上下文吃到多大、一路累计烧了多少。喂给输入框右下角
   * 那行常驻显示。
   *
   * 水位与累计只认主会话最后一道用量刻度——子 agent 各有各的上下文，它们的刻度报的不是
   * 这一场。模型名另外从后往前找第一条带模型名的记录：用量刻度不一定带模型名，而"现在是
   * 谁在答"取最后一条开过口的记录，才对得上中途换过模型这件事。
   * 手上这批记录是别的会话的（切换那一拍）就当还没读到。
   */
  const usageReadout = useMemo<ComposerUsage | null>(() => {
    if (recordsSessionId !== selectedId) return null;
    let context: number | null = null;
    let total: number | null = null;
    for (let i = records.length - 1; i >= 0; i -= 1) {
      const r = records[i];
      if (r.kind !== 'usage.tick' || r.agent_path.length) continue;
      const ctx = r.payload.context_tokens;
      const tot = r.payload.total_tokens;
      context = typeof ctx === 'number' ? ctx : null;
      total = typeof tot === 'number' ? tot : null;
      break;
    }
    let model = '';
    for (let i = records.length - 1; i >= 0; i -= 1) {
      const r = records[i];
      if (r.agent_path.length) continue;
      const m = r.payload.model;
      if (typeof m === 'string' && m) {
        model = m;
        break;
      }
    }
    return { model, context, total };
  }, [records, recordsSessionId, selectedId]);

  /**
   * 起分支（spec 20260928-webui-session-branch）：圈一段原文、写一句话，服务端起一场新会话
   * 专门处理这个旁支问题。**页面不跳走**——主线接着谈，输入框上方一行说分支去了哪，点「打开」
   * 才过去。切走会话或点关闭，这一行就撤。
   */
  const [branchNotice, setBranchNotice] = useState<BranchNotice | null>(null);
  useEffect(() => setBranchNotice(null), [selectedId]);
  /** 每起一次分支加一：回来晚的那次不许盖掉后来那次的提示。 */
  const branchSeq = useRef(0);
  const onBranch = useCallback(
    async (anchor: MarkAnchor, note: string, extras?: BranchExtras) => {
      const parent = selectedId;
      if (!parent) return;
      const seq = (branchSeq.current += 1);
      // 人已经切走、或者又起了一次：这一次的下场不再往那一行上写。
      const current = () =>
        branchSeq.current === seq && usePageStore.getState().workbenchSessionId === parent;
      const show = (next: Omit<BranchNotice, 'parent'>) => {
        if (current()) setBranchNotice({ parent, ...next });
      };
      show({ state: 'starting' });
      let launch;
      try {
        launch = await startBranch(parent, {
          ...anchor,
          note,
          ...(extras?.images?.length ? { images: extras.images } : {}),
          ...(extras?.documents?.length ? { documents: extras.documents } : {}),
          ...(extras?.skills?.length ? { skills: extras.skills } : {}),
          ...(extras?.employee ? { employee: extras.employee } : {}),
        });
      } catch (e) {
        show({ state: 'failed', reason: e instanceof Error ? e.message : String(e) });
        return;
      }
      const title = launch.title;
      if (launch.session_id) {
        show({
          state: launch.recorded === false ? 'unrecorded' : 'ready',
          title,
          child: launch.session_id,
          markNotSaved: launch.mark_saved === false,
        });
        if (current()) void marks.syncBranches();
        void sessions.reload();
        return;
      }
      // 编号要等认领的那两家：先说「正在起」，认到了再给「打开」。服务端认到编号才记账，
      // 所以标注比编号晚到一拍，隔一会儿再取一次。
      show({ state: 'starting', title });
      try {
        const child = await waitForSession(launch.handle);
        show({ state: 'ready', title, child });
        void sessions.reload();
        if (current()) {
          void marks.syncBranches();
          setTimeout(() => {
            if (current()) void marks.syncBranches();
          }, 2_000);
        }
      } catch (e) {
        // 首轮跑完仍没认到编号：分支是起了的，只是关联记不上——与「没起来」分开说。
        const last = await fetchPending(launch.handle).catch(() => null);
        if (last && last.finished && !last.session_id && !last.error) {
          show({ state: 'unrecorded', title, child: null });
        } else {
          show({ state: 'failed', reason: e instanceof Error ? e.message : String(e) });
        }
      }
    },
    [selectedId, marks, sessions]
  );

  const openSession = useCallback(
    (sid: string) => {
      setCreatingNew(false);
      setWorkbenchSessionId(sid);
      void sessions.reload();
    },
    [setWorkbenchSessionId, sessions]
  );

  /**
   * 「这一场改过哪些文件」那一档，以及点开某一份文件的那个浮窗。
   *
   * `useSessionFiles` 本身不自动请求，由下方切会话时的 effect 调用 `ensureFiles()` 触发首拉，
   * 并在缓存命中或完成后保持清单个数即时可见；浮窗按整份清单的下标翻页，所以 `viewerIndex`
   * 指的那一份与清单永远是同一份，不会对错。
   */
  const [filesOpen, setFilesOpen] = useState(false);
  const [terminalOpen, setTerminalOpen] = useState(false);
  const [terminalAliveOverride, setTerminalAliveOverride] = useState<boolean | null>(null);
  const sessionFiles = useSessionFiles(selectedId);
  const [viewerIndex, setViewerIndex] = useState<number | null>(null);
  // 换会话：清单、终端与浮窗一起收掉。浮窗里那份是上一场的文件，留在屏幕上就是摆错了。
  useEffect(() => {
    setFilesOpen(false);
    setTerminalOpen(false);
    setTerminalAliveOverride(null);
    setViewerIndex(null);
  }, [selectedId]);
  // 当后端会话清单里的 `in_tmux` 刷新变化时，清掉旧的终端存活覆盖值，让镜头栏绿点跟上最新实况。
  useEffect(() => {
    setTerminalAliveOverride(null);
  }, [selected?.in_tmux]);
  /**
   * **切到这一场就去取**，不等人点开「文件」那一档。
   *
   * 从前是按需取（点开才读整场记录算），省下每次切会话一遍记录的开销，代价是镜头排上那颗
   * 按钮的**个数成了空的**——「Files」后面什么都没有，点一下才冒出来。旁边几档的数是这一场
   * 的读数，空着看着就是说「没有」，而那是假的（主人 10-10 报的缺陷）。
   *
   * 开销量过：本机最近六场 0.10 / 0.12 / 0.22 / 0.23 / 0.27 / 0.33 秒，80 MB 那场 0.49 秒，
   * 而且跑在服务端的线程里，不占事件循环。换来的是个数当场在、点开清单也不再等第二次。
   *
   * 打开那一档时再 `ensure` 一次是留着的兜底：上一次取失败了，点开就重试。
   */
  const { ensure: ensureFiles, reload: reloadFiles } = sessionFiles;
  const handleSendFileEdit = useCallback(
    (payload: FileEditSendPayload) => {
      setDirectSend({ text: payload.text, at: (directSendSeq.current += 1) });
      reloadFiles();
    },
    [reloadFiles]
  );
  useEffect(() => {
    // `ensure` 本身是稳的，它认哪一场靠的是会话编号——所以这条效应得盯着 `selectedId`
    // 才会在换会话时再跑一趟。
    ensureFiles();
  }, [selectedId, ensureFiles]);
  useEffect(() => {
    if (filesOpen) ensureFiles();
  }, [filesOpen, ensureFiles]);
  /**
   * 这一场跑完的那一刻，把文件清单重取一次。
   *
   * 清单只在切到这场会话时取过（见 `useSessionFiles`）：会话还在跑时取到的是一份只到当时的
   * 快照，它之后再写文件，界面上那份不会自己变，个数就一直停在旧值上。这里只认「这一场从在跑
   * 落下」这一下——换到别的会话不算，它之后再跑一轮、再落下，还会各刷一次。
   *
   * 状态来自左栏那份清单，十五秒一刷；而「跑完」在状态上要等**最后活动过去 90 秒**才
   * 从「在跑」落下（见服务端的 `derive_status`），所以这一下实际是跑完约一分半之后才发生。
   * 十五秒那档只决定它落下的那一刻，页面多久才知道。
   */
  const statusRef = useRef<{ sid: string; status: SessionStatus } | null>(null);
  useEffect(() => {
    const prev = statusRef.current;
    const status = selected?.status ?? null;
    statusRef.current = selectedId && status ? { sid: selectedId, status } : null;
    if (!prev || !status || prev.sid !== selectedId) return;
    if (prev.status === 'running' && status !== 'running') reloadFiles();
  }, [selectedId, selected, reloadFiles]);
  // 清单还没到手上时点了也没得看：浮窗按那一份翻页，空的就是空的。
  const files = sessionFiles.files ?? [];
  const openViewer = useCallback(
    (index: number) => {
      if (files.length) setViewerIndex(index);
    },
    [files.length]
  );
  const stepViewer = useCallback(
    (delta: number) => {
      setViewerIndex((cur) => {
        if (cur === null || !files.length) return cur;
        return (cur + delta + files.length) % files.length;
      });
    },
    [files.length]
  );

  /**
   * 「打开所在目录」：这一下是服务端在**跑 frago 那台机器**上开文件管理器（浏览器自己开不了
   * 本机目录）。开不了要说出来——没反应时人只会以为按钮坏了。
   * 若是从对话链接点开的本机绝对路径（不在会话工作目录或 Write/Edit 清单里），自动回退走
   * 本机通用 `/api/reveal`。
   */
  const onReveal = useCallback(
    (path: string) => {
      if (!selectedId) return;
      revealSessionPath(selectedId, path)
        .catch(async (err: unknown) => {
          const msg = err instanceof Error ? err.message : String(err);
          if (
            path.startsWith('/') &&
            typeof fetch === 'function' &&
            (msg.includes("neither in this session's working directory") ||
              msg.includes('Refused:') ||
              msg.includes('403'))
          ) {
            const res = await fetch(`/api/reveal?path=${encodeURIComponent(path)}`, {
              method: 'POST',
            });
            if (res.ok) return;
          }
          throw err;
        })
        .catch((e: unknown) => {
          showToast(
            t('workbench.files.revealFailed', {
              reason: e instanceof Error ? e.message : String(e),
            }),
            'error'
          );
        });
    },
    [selectedId, showToast, t]
  );

  // L4 六级互斥提示仲裁（Stability Gate 稳定引用 + R3-C1/R3-C2/R3-C5）
  const activeLedgerEntry = useSessionLedgerStore((state) =>
    selectedId ? state.sessionsById[selectedId] : undefined
  );
  const wsConnected = useSessionLedgerStore((state) => state.wsConnected);
  const wsReconciling = useSessionLedgerStore((state) => state.wsReconciling);
  const reconcileOffline = useSessionLedgerStore((state) => state.reconcileOffline);
  const stableNoticeSelector = useMemo(() => createStableWorkbenchNoticeSelector(), []);
  const noticeDecision = stableNoticeSelector({
    entry: activeLedgerEntry,
    wsConnected,
    wsReconciling,
    reconcileOffline,
    effectiveBlockedByCard: sessionQueue.blockedByCard && sessionQueue.items.length > 0,
  });

  // P1-1 修复：绝不将 decision_answer/queue_delete 倒灌进普通输入框；
  // 仅为 ComposerNotice 失败态提供精准按意图类型分派的一键重试出口。
  const latestFailed = useMemo(
    () => selectLatestFailedIntent(activeLedgerEntry),
    [activeLedgerEntry]
  );
  const handleRetryFailedIntent = useCallback(() => {
    if (!selectedId || !latestFailed) return;
    if (latestFailed.kind === 'queue_add' && latestFailed.text.trim()) {
      void sessionQueue.enqueue(latestFailed.text);
      return;
    }
    if (latestFailed.kind === 'decision_answer' && latestFailed.text.trim()) {
      void submitDecisionCard({
        sessionId: selectedId,
        text: latestFailed.text,
        source: 'card',
        recordId: latestFailed.recordId,
        cardSessionId: selectedId,
      });
      return;
    }
    if (latestFailed.kind === 'queue_delete' && latestFailed.targetItemId) {
      void sessionQueue.remove(latestFailed.targetItemId);
      return;
    }
    if (latestFailed.kind === 'queue_resume') {
      void sessionQueue.resume();
    }
  }, [selectedId, latestFailed, sessionQueue]);

  const branchComposerNotice = useMemo<ComposerNotice | null>(() => {
    if (!branchNotice || branchNotice.parent !== selectedId) return null;
    const dismiss = () => setBranchNotice(null);
    const child = branchNotice.child;
    const open = child
      ? { actionLabel: t('workbench.branch.open'), onAction: () => openSession(child) }
      : {};
    switch (branchNotice.state) {
      case 'starting':
        return {
          text: branchNotice.title
            ? t('workbench.branch.startingTitled', { title: branchNotice.title })
            : t('workbench.branch.starting'),
          onDismiss: dismiss,
        };
      case 'ready':
        return {
          text: branchNotice.markNotSaved
            ? `${t('workbench.branch.started', { title: branchNotice.title ?? '' })} ${t('workbench.branch.markNotSaved')}`
            : t('workbench.branch.started', { title: branchNotice.title ?? '' }),
          ...open,
          onDismiss: dismiss,
        };
      case 'unrecorded':
        return { text: t('workbench.branch.notRecorded'), ...open, onDismiss: dismiss };
      default:
        return {
          text: t('workbench.branch.failed', { reason: branchNotice.reason ?? '' }),
          tone: 'error',
          onDismiss: dismiss,
        };
    }
  }, [branchNotice, selectedId, t, openSession]);

  const queueCircuitBreakerReason =
    sessionQueue.queueSuspended && isQueueCircuitBreakerBlockReason(sessionQueue.blockReason)
      ? sessionQueue.blockReason
      : null;

  const disabledHarnesses = useDisabledHarnesses();
  const isSelectedReadOnly = Boolean(
    selected?.read_only || (selected && isHarnessDisabled(selected.family, disabledHarnesses)),
  );

  const composerNotice = useMemo<ComposerNotice | null>(
    () =>
      resolveComposerNotice({
        decision: noticeDecision,
        branchNotice: branchComposerNotice,
        t,
        onCheckStalled: selectedId
          ? () => {
              void checkStalledIntents(selectedId);
            }
          : undefined,
        onDismissFailed: selectedId
          ? () => {
              useSessionLedgerStore.getState().dismissFailedIntent(selectedId);
            }
          : undefined,
        onRetryFailed:
          selectedId && latestFailed && latestFailed.kind !== 'outbound'
            ? handleRetryFailedIntent
            : undefined,
        queueCircuitBreakerReason,
        queueResuming: sessionQueue.resuming,
        onResumeQueue: selectedId
          ? () => {
              void sessionQueue.resume();
            }
          : undefined,
      }),
    [
      noticeDecision,
      branchComposerNotice,
      t,
      selectedId,
      latestFailed,
      handleRetryFailedIntent,
      queueCircuitBreakerReason,
      sessionQueue.resuming,
      sessionQueue.resume,
    ]
  );

  /**
   * 带回主线：分支会话里点了，切回原会话，把分支最后一段代理回复按引用格式落进输入框，
   * 不自动发出。主线那一句**发出成功**才算这条分支收口；填了没发、切走、或者发出去的话里
   * 已经没有这段回复了，都不算——与暂存「用过了」同一个判法。
   */
  // 必须排在上面「换会话把引用收掉」那条之后：同一拍里先清、再填，填进去的才留得住。
  useEffect(() => {
    const back = bringBackRef.current;
    bringBackRef.current = null;
    if (back && selectedId === back.parent) {
      setQuote({ text: back.text, at: (quoteSeq.current += 1) });
      setPendingClose(back);
    } else {
      setPendingClose(null);
    }
  }, [selectedId]);

  const branchParent =
    selected?.relation?.kind === 'branch' && selected.parent_session_id
      ? selected.parent_session_id
      : null;
  // 原会话被删了、或者不在清单里：「带回主线」不出现（spec 边界情况）。
  const canBringBack =
    Boolean(branchParent) && sessions.sessions.some((s) => s.session_id === branchParent);
  const bringBack = useCallback(() => {
    if (!selectedId || !branchParent) return;
    let reply = '';
    if (recordsSessionId === selectedId) {
      for (let i = records.length - 1; i >= 0; i -= 1) {
        const r = records[i];
        if (r.kind !== 'agent.say' || r.agent_path.length) continue;
        const text = typeof r.payload.text === 'string' ? r.payload.text.trim() : '';
        if (text) {
          reply = text;
          break;
        }
      }
    }
    if (!reply) {
      showToast(t('workbench.branch.noReply'), 'error');
      return;
    }
    bringBackRef.current = { parent: branchParent, child: selectedId, text: reply };
    setCreatingNew(false);
    setWorkbenchSessionId(branchParent);
  }, [selectedId, branchParent, records, recordsSessionId, setWorkbenchSessionId, showToast, t]);

  /** 关系账与主线标注由服务端一起改；改完把主线的虚线换成中性底、左栏跟着刷新。 */
  const settleBranch = useCallback(
    async (parent: string, child: string, by: 'bring-back' | 'manual') => {
      try {
        await closeBranch(parent, child, by);
        if (usePageStore.getState().workbenchSessionId === parent) await marks.syncBranches();
        void sessions.reload();
      } catch (e) {
        showToast(
          t('workbench.branch.closeFailed', { reason: e instanceof Error ? e.message : String(e) }),
          'error'
        );
      }
    },
    [marks, sessions, showToast, t]
  );

  /**
   * 一单发出成功之后该发生的三件事：带出去的引用落成标注、带出去的暂存标用过、带回主线
   * 的那条分支收口。三张账各自按信封编号取、取完即删，所以同一单每件事只做一次，谁先到
   * 谁做。
   *
   * **「发出成功」认的是这句话落进会话，不是发送接口回来。** 那条接口要等整整一轮说完
   * 才回来，上限 180 秒；这一轮跑得比它久（常事），它就以超时收场，而那时话早已在会话
   * 里，页面按「已送达」悄悄收掉、不再走成功那条路——症状是发出去了、引用不上色、暂存
   * 不转用过、分支不收口。所以主路是进度里「进了会话 / 进了插话队列」那一步，接口回来
   * 那条留着兜底（人早切走了、进度认不出落地时靠它）。
   */
  const landOutbound = useCallback(
    (outboundId: string) => {
      landQuotes(outboundId);
      const aboard = riding.current.get(outboundId);
      if (aboard) {
        riding.current.delete(outboundId);
        markUsed(aboard.ids, aboard.sid);
      }
      const back = ridingBranch.current.get(outboundId);
      if (back) {
        ridingBranch.current.delete(outboundId);
        void settleBranch(back.parent, back.child, 'bring-back');
      }
    },
    [landQuotes, markUsed, settleBranch]
  );
  useEffect(() => {
    for (const tr of trails) {
      if (tr.steps.failed !== undefined) continue;
      if (tr.steps.in_the_session !== undefined || tr.steps.queued !== undefined) landOutbound(tr.id);
    }
  }, [trails, landOutbound]);

  /**
   * 交接到新会话。拼第一句话、起名都在服务端；这里只把回执当成一次普通的新建接过去——
   * 左栏「正在启动」、认到编号自动切过去，都走新建会话那一条路。
   */
  const [handingOff, setHandingOff] = useState(false);
  const handingOffRef = useRef(false);
  const handoff = async () => {
    if (!selectedId || handingOffRef.current) return;
    handingOffRef.current = true;
    setHandingOff(true);
    try {
      const pending = await handoffSession(selectedId);
      setCreatingNew(false);
      setWorkbenchSessionId(null);
      begin(pending, t('workbench.composer.handoffLaunchText', { title: pending.old_title }));
      void sessions.reload();
      showToast(
        t('workbench.composer.handoffDone', { old: pending.old_title, new: pending.new_title }),
        'success'
      );
    } catch (e) {
      showToast(
        t('workbench.composer.handoffFailed', { reason: e instanceof Error ? e.message : String(e) }),
        'error'
      );
    } finally {
      handingOffRef.current = false;
      setHandingOff(false);
    }
  };

  /**
   * 页头标题：支持人类直接在原文上点击修改，或点星号按钮让 CoreAgent 单轮对话生成标题。
   * 改动存进 `~/.frago/sessions/<家族>/<编号>/workbench-title.json`，WebUI 优先显示它。
   */
  const [editingTitle, setEditingTitle] = useState(false);
  const [titleDraft, setTitleDraft] = useState('');
  const titleDiscardedRef = useRef(false);
  const [generatingTitleId, setGeneratingTitleId] = useState<string | null>(null);
  const generatingTitle = Boolean(selected && generatingTitleId === selected.session_id);
  const selectedTitle = selected
    ? stripTextQuoteBlocks(stripWebBridgeContext(selected.title)) || selected.title
    : '';

  useEffect(() => {
    setEditingTitle(false);
    setTitleDraft('');
    titleDiscardedRef.current = false;
  }, [selectedId]);

  const startTitleEdit = () => {
    if (!selected || generatingTitle) return;
    titleDiscardedRef.current = false;
    setTitleDraft(selectedTitle);
    setEditingTitle(true);
  };

  const commitTitleEdit = async () => {
    if (titleDiscardedRef.current) {
      titleDiscardedRef.current = false;
      return;
    }
    if (!editingTitle || !selected) return;
    setEditingTitle(false);
    const cleaned = titleDraft.replace(/\s+/g, ' ').trim();
    if (!cleaned || cleaned === selectedTitle) {
      setTitleDraft(selectedTitle);
      return;
    }
    const sid = selected.session_id;
    const prevTitle = selected.title;
    sessions.setSessionTitle?.(sid, cleaned);
    try {
      const res = await updateSessionTitle(sid, cleaned);
      sessions.setSessionTitle?.(sid, res.title);
    } catch (e) {
      sessions.setSessionTitle?.(sid, prevTitle);
      showToast(
        t('workbench.page.titleSaveFailed', {
          reason: e instanceof Error ? e.message : String(e),
        }),
        'error'
      );
    }
  };

  const handleGenerateTitle = async () => {
    if (!selected || generatingTitle) return;
    const sid = selected.session_id;
    setEditingTitle(false);
    setGeneratingTitleId(sid);
    try {
      const res = await generateSessionTitle(sid);
      sessions.setSessionTitle?.(sid, res.title);
    } catch (e) {
      showToast(
        t('workbench.page.titleGenerateFailed', {
          reason: e instanceof Error ? e.message : String(e),
        }),
        'error'
      );
    } finally {
      setGeneratingTitleId((cur) => (cur === sid ? null : cur));
    }
  };

  const activeStackMarks = useMemo(
    () => marks.marks.filter((m) => m.kind === 'stack' && !m.used),
    [marks.marks]
  );
  const quoteMarks = useMemo(
    () => marks.marks.filter((m) => m.kind === 'quote'),
    [marks.marks]
  );
  const loadedRecordIds = useMemo(
    () => new Set((recordsSessionId === selectedId ? records : []).map((r) => r.id)),
    [records, recordsSessionId, selectedId]
  );
  const unloadedMarkIds = useMemo(
    () =>
      new Set(
        [...activeStackMarks, ...quoteMarks]
          .filter((m) => !loadedRecordIds.has(m.record_id))
          .map((m) => m.id)
      ),
    [activeStackMarks, quoteMarks, loadedRecordIds]
  );

  const hasMainPane = Boolean(selectedId || isInboxOpen || showLaunch || creatingNew);

  return (
    /* 方案 4A 两栏布局：左栏会话清单 288px + 主栏记录流；右栏拆分移除，暂存交互收拢到滚动条轨道。 */
    <div
      data-session-menu-page
      className="grid h-full min-h-0 w-full flex-1 grid-cols-[288px_minmax(0,1fr)] phone:grid-cols-1"
    >
      {/* 手机上一次只放得下一栏：没选会话时给清单，选了或正在新建时整屏让给中栏。 */}
      <div className={`min-h-0 min-w-0 ${hasMainPane ? 'phone:hidden' : ''}`}>
        <SessionRail
          state={sessions}
          selectedId={creatingNew || isInboxOpen ? null : selectedId}
          onSelect={(sid) => {
            setCreatingNew(false);
            setWorkbenchSessionId(sid);
          }}
          creatingNew={creatingNew}
          onToggleNew={() => setCreatingNew((v) => !v)}
          inbox={inbox}
          isInboxOpen={isInboxOpen}
          onOpenInbox={(proposalId) => {
            setCreatingNew(false);
            setStackPopover(null);
            if (proposalId) {
              inbox.setSelectedProposalId(proposalId);
            }
            setWorkbenchSessionId('inbox');
          }}
          launch={launch}
          onDismissLaunch={dismiss}
          onCreated={(pending, text) => {
            setCreatingNew(false);
            setWorkbenchSessionId(null);
            begin(pending, text);
          }}
          views={views}
          forYou={forYou}
          sendingId={sendingId}
          busyId={busyId}
          pins={pins}
          onOpenTimeline={() => setTimelineOpen(true)}
          today={today}
          holdId={holdId}
          decisionCardOf={decisionCardOf}
          callbackSessionIds={callbackSessionIds}
          onSessionDeleted={(sid) => {
            if (sid === selectedId) setWorkbenchSessionId(null);
          }}
        />
      </div>

      <div
        style={mainPaneTrackStyle}
        data-testid="detail-main-pane"
        data-detail-tier={detailTrack.tier}
        className={`flex min-h-0 min-w-0 flex-col bg-bg-primary ${
          hasMainPane ? '' : 'phone:hidden'
        }`}
      >
        {creatingNew ? (
          <NewSessionModal
            isOpen={creatingNew}
            initialDraft={retryDraft}
            onClose={() => {
              setCreatingNew(false);
              setRetryDraft(null);
            }}
            onCreated={(pending, text, draft) => {
              setCreatingNew(false);
              setRetryDraft(null);
              setWorkbenchSessionId(null);
              begin(pending, text, draft);
            }}
          />
        ) : isInboxOpen ? (
          <DecisionInboxView
            inbox={inbox}
            onBackToSessions={() => {
              setCreatingNew(false);
              const prevId = lastSessionIdRef.current;
              const validPrev =
                prevId && sessions.sessions.some((s) => s.session_id === prevId) ? prevId : null;
              setWorkbenchSessionId(validPrev);
            }}
            onOpenSession={(sid) => {
              setCreatingNew(false);
              openSession(sid);
            }}
          />
        ) : (
          <>
        {/* 页头两行：标题独占一行，状态 · 哪家 CLI · 目录另起一行（原型 20260924-page-polish）。
            整条 52px 高、左右 16px，与原型一致。 */}
        <header className="flex h-[52px] shrink-0 items-center gap-2.5 border-b border-border-color px-4">
          {selectedId ? (
            <button
              type="button"
              onClick={() => setWorkbenchSessionId(null)}
              className="hidden shrink-0 text-text-muted hover:text-text-primary phone:block"
              aria-label={t('workbench.page.backToList')}
            >
              <ChevronLeft size={16} />
            </button>
          ) : null}
          {selected?.employee_id ? (() => {
            const empId = selected.employee_id;
            const empName = selected.employee_title || empId;
            const openHeaderAvatar = () => {
              const storeEmp = useDataStore
                .getState()
                .employees?.find((e) => e.member_post_id === empId);
              setAvatarTarget({
                member_post_id: empId,
                title: storeEmp?.title || empName,
                avatar_resolved: storeEmp?.avatar_resolved ?? selected.employee_avatar ?? null,
              });
            };
            return (
              <EmployeeAvatar
                asButton
                employeeId={empId}
                avatar={selected.employee_avatar}
                size={28}
                className="ch-av-btn"
                testId="session-header-avatar"
                title={t('employees.avatar.changeHeaderTitle', { name: empName })}
                ariaLabel={t('employees.avatar.changeHeaderTitle', { name: empName })}
                onClick={openHeaderAvatar}
                overlay={
                  <span className="ch-av-tip" aria-hidden="true">
                    <Pencil size={8} strokeWidth={2.2} />
                  </span>
                }
              />
            );
          })() : showLaunch && launch?.employeeId ? (
            <EmployeeAvatar
              employeeId={launch.employeeId}
              size={28}
              testId="session-header-avatar"
              ariaLabel={launch.employeeTitle || launch.employeeId}
            />
          ) : null}
          <div className="flex min-w-0 flex-1 flex-col justify-center">
            {selected ? (
              <div className="flex min-w-0 items-center gap-1.5">
                {editingTitle ? (
                  <input
                    autoFocus
                    type="text"
                    data-testid="session-detail-title-input"
                    value={titleDraft}
                    maxLength={120}
                    placeholder={t('workbench.page.titlePlaceholder')}
                    onChange={(e) => setTitleDraft(e.target.value)}
                    onBlur={() => void commitTitleEdit()}
                    onKeyDown={(e) => {
                      if (e.key === 'Enter') {
                        e.preventDefault();
                        void commitTitleEdit();
                      } else if (e.key === 'Escape') {
                        e.preventDefault();
                        titleDiscardedRef.current = true;
                        setTitleDraft(selectedTitle);
                        setEditingTitle(false);
                      }
                    }}
                    className="min-w-0 flex-1 rounded-[4px] border border-border-accent bg-bg-card px-1.5 py-0 text-[14px] font-semibold leading-[1.3] text-text-primary outline-none"
                  />
                ) : (
                  <h1
                    data-testid="session-detail-title"
                    title={t('workbench.page.editTitleHint')}
                    onClick={startTitleEdit}
                    className="min-w-0 cursor-text truncate rounded-[4px] px-0.5 -mx-0.5 text-[14px] font-semibold leading-[1.3] text-text-primary transition-colors hover:bg-bg-hover"
                  >
                    {selectedTitle}
                  </h1>
                )}
                <button
                  type="button"
                  data-testid="session-detail-title-generate"
                  disabled={generatingTitle}
                  onClick={() => void handleGenerateTitle()}
                  title={
                    generatingTitle
                      ? t('workbench.page.generatingTitle')
                      : t('workbench.page.generateTitle')
                  }
                  aria-label={
                    generatingTitle
                      ? t('workbench.page.generatingTitle')
                      : t('workbench.page.generateTitle')
                  }
                  className="flex h-5 w-5 shrink-0 items-center justify-center rounded-[4px] text-text-muted transition-colors hover:bg-bg-hover hover:text-accent-primary disabled:cursor-wait disabled:opacity-60"
                >
                  {generatingTitle ? (
                    <Loader2 size={13} className="animate-spin text-accent-primary" />
                  ) : (
                    <Star size={13} />
                  )}
                </button>
              </div>
            ) : (
              <h1 className="min-w-0 truncate text-[14px] font-semibold leading-[1.3] text-text-primary">
                {showLaunch
                  ? (launch?.text
                      ? stripTextQuoteBlocks(stripWebBridgeContext(launch.text)) || launch.text
                      : t('workbench.launch.railTitle'))
                  : t('workbench.page.title')}
              </h1>
            )}
            {selected ? (
              <div data-testid="head-meta" className="wb-meta">
                {selected.employee_id ? (() => {
                  const empId = selected.employee_id;
                  const empName = selected.employee_title || empId;
                  return (
                    <>
                      <button
                        type="button"
                        className="ch-emp-chip"
                        data-testid="session-header-emp-chip"
                        title={t('employees.avatar.changeHeaderTitle', { name: empName })}
                        onClick={() => {
                          const storeEmp = useDataStore
                            .getState()
                            .employees?.find((e) => e.member_post_id === empId);
                          setAvatarTarget({
                            member_post_id: empId,
                            title: storeEmp?.title || empName,
                            avatar_resolved:
                              storeEmp?.avatar_resolved ?? selected.employee_avatar ?? null,
                          });
                        }}
                      >
                        {empName}
                      </button>
                      <span aria-hidden className="wb-meta-sep">·</span>
                    </>
                  );
                })() : null}
                {headLifecyclePill === 'running' ? (
                  <>
                    <span
                      data-testid="hdr-status-running"
                      className="wb-status-pill running"
                    >
                      <span aria-hidden className="pill-dot" />
                      <span>Running</span>
                    </span>
                    <span aria-hidden className="wb-meta-sep">·</span>
                  </>
                ) : headLifecyclePill === 'abort' ? (
                  <>
                    <span
                      data-testid="hdr-status-abort"
                      className="wb-status-pill abort"
                    >
                      <span aria-hidden className="pill-dot" />
                      <span>{t('workbench.status.toolAborted')}</span>
                    </span>
                    <span aria-hidden className="wb-meta-sep">·</span>
                  </>
                ) : headLifecyclePill === 'wait' ? (
                  <>
                    <span
                      data-testid="hdr-status-wait"
                      className="wb-status-pill wait"
                    >
                      <span aria-hidden className="pill-dot" />
                      <span>{t('workbench.status.awaitingInputDetail')}</span>
                    </span>
                    <span aria-hidden className="wb-meta-sep">·</span>
                  </>
                ) : headLifecyclePill === 'done' ? (
                  <>
                    <span
                      data-testid="hdr-status-done"
                      className="wb-status-pill done"
                    >
                      <span aria-hidden className="pill-dot" />
                      <span>{t('workbench.status.done')}</span>
                    </span>
                    <span aria-hidden className="wb-meta-sep">·</span>
                  </>
                ) : null}
                <span
                  data-testid="head-dual-state"
                  data-state={sessionRunning ? 'busy' : 'idle'}
                  className={`cbox-state-chip ${sessionRunning ? 'is-busy' : 'is-idle'}`}
                >
                  <span aria-hidden className="csc-dot" />
                  <span>
                    {sessionRunning
                      ? t('workbench.composer.dualState.headBusy')
                      : t('workbench.composer.dualState.headIdle')}
                  </span>
                </span>
                <span aria-hidden className="wb-meta-sep">·</span>
                {headStatus ? (
                  // 状态字放得下就全写，放不下自己截断——它原先是不收缩的，长了就把右边
                  // 目录整段挤没；目录截断还看得出是哪一层，状态截断靠 title 补全。
                  <span
                    data-testid="head-status"
                    title={headStatus.text}
                    className={`flex min-w-0 items-center gap-1 ${
                      headStatus.live ? 'text-accent-primary' : 'text-text-secondary'
                    } ${headStatus.live ? 'shrink-0' : ''}`}
                  >
                    {headStatus.live ? (
                      <span aria-hidden className="h-1.5 w-1.5 shrink-0 rounded-full bg-accent-primary" />
                    ) : null}
                    {/* 原型的 For you 是一枚标签，不是文字。 */}
                    {headStatus.forYou ? <ForYouChip testid="head-for-you-chip" /> : null}
                    <span className="min-w-0 truncate">{headStatus.text}</span>
                    <span aria-hidden className="wb-meta-sep">·</span>
                  </span>
                ) : null}
                {/* 哪家 CLI 在跑：这一场的固定属性，跟目录同属一段，跟在会变的状态之后。
                    名字不缩、目录让位——名字只有「Claude Code」几个字，缩了就认不出是哪一家；
                    目录本来就长，压到 56px 仍看得见开头是哪一层（原型 20260924-page-polish 五改）。 */}
                {selected.family ? (
                  <>
                    <span
                      data-testid="head-agent"
                      className="wb-meta-attr"
                      title={t('workbench.page.srcHint', { name: familyLabel(selected.family) })}
                    >
                      {familyLabel(selected.family)}
                    </span>
                    <span aria-hidden className="wb-meta-sep">·</span>
                  </>
                ) : null}
                <span
                  data-testid="head-directory"
                  className="wb-meta-path"
                  title={t('workbench.page.dirHint', { dir: selected.directory })}
                >
                  {shortenPathMiddle(withTilde(selected.directory))}
                </span>
              </div>
            ) : showLaunch && launch ? (
              <div data-testid="head-meta" className="wb-meta">
                {launch.employeeTitle ? (
                  <>
                    <span className="ch-emp-chip">{launch.employeeTitle}</span>
                    <span aria-hidden className="wb-meta-sep">·</span>
                  </>
                ) : null}
                {launch.phase === 'failed' ? (
                  <span
                    data-testid="head-launch-status"
                    data-phase="failed"
                    className="flex min-w-0 shrink-0 items-center gap-1 text-accent-error"
                  >
                    <AlertTriangle size={11} className="shrink-0" />
                    <span className="truncate">{t('workbench.launch.failedTitle')}</span>
                    <span aria-hidden className="wb-meta-sep">·</span>
                  </span>
                ) : (
                  <>
                    {launch.phase !== 'claiming' ? (
                      <>
                        <span
                          data-testid="head-dual-state"
                          data-state="busy"
                          className="cbox-state-chip is-busy"
                        >
                          <span aria-hidden className="csc-dot" />
                          <span>{t('workbench.composer.dualState.headBusy')}</span>
                        </span>
                        <span aria-hidden className="wb-meta-sep">·</span>
                      </>
                    ) : null}
                    <span
                      data-testid="head-launch-status"
                      data-phase={launch.phase}
                      className="flex min-w-0 shrink-0 items-center gap-1 text-accent-primary"
                    >
                      {launch.phase === 'claiming' ? (
                        <Loader2 size={10} className="shrink-0 animate-spin" />
                      ) : (
                        <span aria-hidden className="h-1.5 w-1.5 shrink-0 rounded-full bg-accent-primary" />
                      )}
                      <span className="truncate">
                        {launch.phase === 'claiming'
                          ? t('workbench.launch.railClaiming', { name: launch.agentName })
                          : t('workbench.launch.railWarming', { name: launch.agentName })}
                      </span>
                      <span aria-hidden className="wb-meta-sep">·</span>
                    </span>
                  </>
                )}
                <span className="wb-meta-attr">{launch.agentName}</span>
                <span aria-hidden className="wb-meta-sep">·</span>
                <span className="wb-meta-path" title={t('workbench.page.dirHint', { dir: launch.cwd })}>
                  {shortenPathMiddle(withTilde(launch.cwd))}
                </span>
              </div>
            ) : null}
          </div>
          {/* 用量月历的入口搬去了左栏底部：那里是「我还剩多少」的位置，与额度条并排。
              它本来就不是会话页专属的东西，挂在这一页的标题栏上只是它当初落脚的地方。 */}
          {/* 这一行的最右是一个「…」，与左栏会话卡上的是同一份菜单：Pin / Unpin、Put in group ｜
              Close tmux session（只在开在 tmux 里时出现，在干活先确认）｜ Delete session（先确认）。
              关掉之后清单重取；删掉之后中栏退回清单态——再停在那一场上，记录流对着一个已经
              不存在的编号接着问。 */}
          {selected && activeSessionOverlay && activeSessionOverlay.minimized ? (
            <button
              type="button"
              data-testid="head-return-recipe-pill"
              className="wb-return-recipe-pill"
              title={t('workbench.recipeOverlay.returnPillTitle')}
              onClick={() => restoreSessionRecipeOverlay(selected.session_id)}
            >
              <Layers size={13} strokeWidth={1.8} aria-hidden="true" />
              <span>
                {t('workbench.recipeOverlay.returnPill', {
                  name:
                    activeSessionOverlay.recipeTitle ||
                    activeSessionOverlay.recipeName.replace(/_/g, ' '),
                })}
              </span>
            </button>
          ) : null}
          {selected ? (
            <SessionMenu
              session={selected}
              variant="header"
              pinned={pins.isPinned(selected.session_id)}
              onTogglePin={(s) => void pins.toggle(s.session_id).catch((e: unknown) =>
                showToast(e instanceof Error ? e.message : t('workbench.errors.pinSaveFailedPlain'), 'error')
              )}
              pickedToday={pickedToday.has(selected.session_id)}
              onRemoveToday={(s) => void today.toggle(s.session_id).catch((e: unknown) =>
                showToast(e instanceof Error ? e.message : t('workbench.errors.todaySaveFailedPlain'), 'error')
              )}
              inTmux={selectedInTmux}
              busyTurn={inFlight}
              onCopy={handleCopy}
              copied={copiedId === selected.session_id}
              onHandoff={() => void handoff()}
              handingOff={handingOff}
              onStopped={() => {
                forYou.refresh();
                void sessions.reload();
                void sessionChildren.reload();
              }}
              onDeleted={() => {
                setWorkbenchSessionId(null);
                void sessions.reload();
              }}
              boundSelector="[data-session-menu-page]"
            />
          ) : null}
        </header>

        <div
          ref={splitBodyRef}
          data-testid="detail-split-body"
          className={`wb-detail-split relative flex min-h-0 min-w-0 flex-1 flex-row overflow-hidden${
            hasCiteDrawer ? ' has-cite-drawer' : ''
          }${isResizingCite ? ' is-resizing' : ''}`}
        >
        <div
          ref={streamColRef}
          data-testid="detail-stream-col"
          className="wb-detail-stream-col flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden"
        >
        {!showLaunch && isToolAborted && selected ? (
          <div
            role="alert"
            data-testid="top5-abort-alert"
            className="abort-alert-bar"
          >
            <div className="abort-alert-main">
              <AlertTriangle size={15} className="abort-alert-ic" aria-hidden="true" />
              <div className="abort-alert-copy">
                <div className="abort-alert-title">{t('workbench.abort.bannerTitle')}</div>
                <div className="abort-alert-desc">
                  {selected.abort_reason &&
                  selected.abort_reason !== 'process_terminated_mid_turn'
                    ? selected.abort_reason
                    : abortedToolInfo?.name
                      ? t('workbench.abort.bannerDescTool', { tool: abortedToolInfo.name })
                      : t('workbench.abort.bannerDescDefault')}
                </div>
              </div>
            </div>
            <div className="abort-alert-actions">
              {abortedToolInfo?.id ? (
                <button
                  type="button"
                  data-testid="top5-locate-abort"
                  onClick={handleLocateAbort}
                  className="abort-btn"
                >
                  <Crosshair size={13} aria-hidden="true" />
                  <span>{t('workbench.abort.locate')}</span>
                </button>
              ) : null}
              <button
                type="button"
                data-testid="top5-resume-turn"
                onClick={handleResumeFromAbort}
                className="abort-btn primary"
              >
                <RotateCcw size={13} aria-hidden="true" />
                <span>{t('workbench.abort.resume')}</span>
              </button>
            </div>
          </div>
        ) : null}

        <div className="min-h-0 flex-1">
            <DecisionCardContext.Provider value={cards.host}>
            <RecordStream
              sessionId={selectedId}
              pendingLaunch={showLaunch ? launch : null}
              onDismissLaunch={dismiss}
              onEditRetryLaunch={() => {
                if (launch) {
                  setRetryDraft(
                    launch.draft ?? {
                      text: launch.text,
                      images: [],
                      documents: [],
                      cwd: launch.cwd,
                    }
                  );
                }
                dismiss();
                setCreatingNew(true);
              }}
              forYou={Boolean(selectedId && forYou.infoOf(selectedId))}
              // 换会话那一拍手上还是上一场的记录，不摆出来：摆了人会以为新这一场就长这样。
              records={recordsSessionId === selectedId ? records : []}
              loading={loading}
              loadingOlder={loadingOlder}
              hasOlder={hasOlder}
              error={error}
              onLoadOlder={loadOlder}
              awaitingAgent={awaitingAgent}
              sessionRunning={sessionRunning}
              trails={trails}
              scrollTarget={scrollTarget}
              abortedToolCallId={isToolAborted ? (abortedToolInfo?.id ?? null) : null}
              abortLocateSeq={abortLocateSeq}
              onQuote={(text, anchor) => {
                setQuote({ text, at: (quoteSeq.current += 1) });
                // 这一刻只记成待发出，发出成功才留痕——见 `pendingQuotes`。
                if (anchor) setPendingQuotes((prev) => [...prev, anchor]);
              }}
              onStack={(anchor, note) => marks.addMark({ kind: 'stack', ...anchor, note })}
              onBranch={
                isSelectedReadOnly
                  ? undefined
                  : (anchor, note, extras) => void onBranch(anchor, note, extras)
              }
              onOpenBranch={openSession}
              onCloseBranch={(mark) => {
                if (selectedId && mark.child_session_id) {
                  void settleBranch(selectedId, mark.child_session_id, 'manual');
                }
              }}
              marks={marks.marks}
              minimap
              inDraftMarkIds={inDraftMarkIds}
              stackPopover={stackPopover}
              onOpenStackPopover={setStackPopover}
              onStreamViewChange={handleStreamViewChange}
              onStreamScrollbarWidthChange={setStreamSbw}
              onSelectSession={openSession}
              locateTarget={locateTarget}
              onLocateResult={onLocateResult}
              onLocateMark={(mark) => {
                onLocateResult(mark.id, 'found');
                setLocateTarget({ mark, at: Date.now() });
                setStackPopover(null);
              }}
              /* 「文件」那一档：与镜头同一排的兄弟按钮，清单由这一页备好交过来——它要调
                 这一页的浮窗、要在换会话时跟着收掉，状态留在这一页才不用两头同步。 */
              filesView={
                <SessionFiles
                  files={sessionFiles.files}
                  loading={sessionFiles.loading}
                  error={sessionFiles.error}
                  onOpen={openViewer}
                  onReload={sessionFiles.reload}
                />
              }
              filesOpen={filesOpen}
              onFilesOpenChange={setFilesOpen}
              filesCount={sessionFiles.files?.length ?? null}
              /* 还没数出来、而且没出错 → 那一档后面写个省略号。出错就不写：个数出不来是
                 因为有故障，那时该说的是故障，不是「正在数」。 */
              filesPending={sessionFiles.files === null && sessionFiles.error === null}
              terminalView={({ counts, switchToTalk }) => (
                <SessionTerminal
                  sessionId={selectedId}
                  open={terminalOpen}
                  session={selected}
                  sessionRunning={sessionRunning}
                  awaitingTurn={Boolean(awaitingAgent || inFlight)}
                  usage={usageReadout}
                  recordCounts={{ all: counts.all, talk: counts.talk }}
                  hasOlderRecords={hasOlder}
                  onAliveChange={(alive) => {
                    setTerminalAliveOverride(alive);
                    if (!alive && selected?.in_tmux) {
                      forYou.refresh();
                      void sessions.reload();
                      void sessionChildren.reload();
                    }
                  }}
                  onStopped={() => {
                    forYou.refresh();
                    void sessions.reload();
                    void sessionChildren.reload();
                  }}
                  onSwitchToTalk={switchToTalk}
                  onFocusComposer={() => {
                    document
                      .querySelector<HTMLTextAreaElement>('[data-testid="composer-input"]')
                      ?.focus();
                  }}
                />
              )}
              terminalOpen={terminalOpen}
              onTerminalOpenChange={setTerminalOpen}
              terminalAlive={terminalAliveOverride ?? selectedInTmux}
              usage={usageReadout}
              sessionFiles={sessionFiles.files}
              onRevealFile={onReveal}
              onPackPrompt={(payload) =>
                setPackedPrompt({ ...payload, at: (packedSeq.current += 1) })
              }
              onSendFileEdit={handleSendFileEdit}
              observer={observer}
              childrenData={sessionChildren.data}
              childrenLoading={sessionChildren.loading}
              fileViewerOpen={viewerIndex !== null}
              onCloseStackPopover={closeStackPopover}
              onCloseFileViewer={() => setViewerIndex(null)}
              citeDrawer={citeDrawer}
              onCiteDrawerChange={setCiteDrawer}
              externalCiteDrawer
              citePeekRequest={
                selectedId && citePeekRequest?.sessionId === selectedId ? citePeekRequest : null
              }
            />
            </DecisionCardContext.Provider>
        </div>

        {/* 统一真实两头圆胶囊输入框：新建空窗期（sessionId 尚未认领）照常可打字草拟并提示就绪后继续追问 */}
        {showLaunch && launch?.phase === 'failed' ? null : (
        <Composer
          sessionId={selectedId}
          family={selected?.family ?? null}
          readOnly={isSelectedReadOnly}
          launchPending={Boolean(showLaunch && launch && !selectedId && launch.phase !== 'failed')}
          // 上沿那条线上的小人跟着这一场走：会话在跑、或者刚发出去还没等到 agent 开口，
          // 他就在线上踱步；两样都落下他才坐下。
          running={sessionRunning || Boolean(showLaunch && launch && launch.phase !== 'failed')}
          onSendStart={cards.onSendStart}
          onIntentCreated={registerRidingForIntent}
          onSendFailed={cards.onSendFailed}
          answer={cards.answer}
          directSend={directSend}
          deliveredAt={deliveredAt}
          outbound={outbound}
          trails={trails}
          onShowInStream={(recordId) => setScrollTarget({ recordId, at: Date.now() })}
          quote={quote}
          removeQuoteByMarkId={removeQuoteByMarkId}
          onQuotesChange={setComposerQuotes}
          stackCount={activeStackMarks.length}
          quoteCount={quoteMarks.length}
          showStackPill={streamNonRail || isNarrowViewport || hasCiteDrawer}
          onOpenStackSummary={handleOpenStackSummaryFromComposer}
          packedPrompt={packedPrompt}
          notice={composerNotice}
          onBringBack={canBringBack ? bringBack : undefined}
          queueItems={sessionQueue.items}
          queueBlockedByCard={sessionQueue.blockedByCard}
          queueSuspended={sessionQueue.queueSuspended}
          queueBlockReason={sessionQueue.blockReason}
          onInterruptSent={() => {
            void sessionQueue.reload();
            void reload();
            void sessions.reload();
          }}
          onStopped={() => {
            forYou.refresh();
            void reload();
            void sessions.reload();
            void sessionChildren.reload();
          }}
          onEnqueue={sessionQueue.enqueue}
          onRemoveQueueItem={sessionQueue.remove}
          onMoveQueueItem={sessionQueue.move}
          callbackInbox={callbackInbox.inbox}
          callbackHolding={callbackHolding}
          onOpenRecipeOverlay={selectedId ? handleComposerOpenRecipeOverlay : undefined}
          onSent={(outboundId) => {
            void reload();
            void sessions.reload();
            void callbackInbox.reload();
            if (outboundId) landOutbound(outboundId);
          }}
        />
        )}
        </div>
        {hasCiteDrawer && selectedId && citeDrawer ? (
          <>
            <div
              role="separator"
              aria-orientation="vertical"
              aria-label={t('workbench.citations.resizerAria')}
              data-testid="cite-drawer-resizer"
              title={t('workbench.citations.resizerHint')}
              className={`cite-resizer${isResizingCite ? ' is-dragging' : ''}`}
              onPointerDown={handleCiteResizeStart}
              onDoubleClick={handleResetCiteWidth}
            />
            <CiteDrawer
              sessionId={selectedId}
              target={citeDrawer}
              widthPct={citeDrawerWidthPct}
              isWide={isCiteDrawerWide}
              onToggleWide={handleToggleCiteWide}
              onClose={() => setCiteDrawer(null)}
              onReveal={onReveal}
              onOpenFullViewer={(p, line) => {
                setCiteDrawer(null);
                setCitePeekRequest({
                  sessionId: selectedId,
                  path: p,
                  line,
                  scope: 'cited',
                  at: (citePeekSeq.current += 1),
                });
              }}
            />
          </>
        ) : null}
        </div>
          </>
        )}
      </div>

      {selectedId ? (
        <StackPopover
          state={stackPopover}
          marks={marks.marks}
          inDraftMarkIds={inDraftMarkIds}
          unloadedMarkIds={unloadedMarkIds}
          locateState={locateState}
          onClose={closeStackPopover}
          onSwitchToItem={(markId, backTo) =>
            setStackPopover((prev) =>
              prev
                ? {
                    mode: 'item',
                    markId,
                    anchorRect: prev.anchorRect,
                    triggerEl: prev.triggerEl,
                    placement: prev.placement,
                    backTo,
                  }
                : null
            )
          }
          onBack={() =>
            setStackPopover((prev) => {
              if (!prev || prev.mode !== 'item' || !prev.backTo) return prev;
              if (prev.backTo.mode === 'cluster') {
                return {
                  mode: 'cluster',
                  clusterId: prev.backTo.clusterId,
                  markIds: prev.backTo.markIds,
                  anchorRect: prev.anchorRect,
                  triggerEl: prev.triggerEl,
                  placement: prev.placement,
                };
              }
              return {
                mode: 'summary',
                anchorRect: prev.anchorRect,
                triggerEl: prev.triggerEl,
                placement: prev.placement,
              };
            })
          }
          onFill={fillFromStack}
          onRemoveFromDraft={removeFromDraft}
          onLocate={(mark) => {
            onLocateResult(mark.id, 'found');
            setLocateTarget({ mark, at: Date.now() });
            setStackPopover(null);
          }}
          onDelete={deleteStackWithUndo}
          onNoteChange={marks.setNote}
        />
      ) : null}

      {undoDeleteToast ? (
        <div
          className="stack-toast"
          data-testid="stack-delete-toast"
          role="status"
          aria-live="polite"
        >
          <span>{t('workbench.stack.deletedToast')}</span>
          <button
            type="button"
            data-testid="stack-toast-undo"
            className="stack-toast-undo"
            onClick={undoDeleteStack}
          >
            {t('workbench.stack.undo')}
          </button>
        </div>
      ) : null}

      {/* 浮窗挂在整页这一层，不挂在记录流里面：它要盖住整屏（连同左栏），摆在中栏里
          会被那一栏的滚动区裁掉一半。 */}
      {selectedId && viewerIndex !== null && files[viewerIndex] ? (
        <FileViewer
          sessionId={selectedId}
          files={files}
          index={viewerIndex}
          onClose={() => setViewerIndex(null)}
          onStep={stepViewer}
          onReveal={onReveal}
          onPackPrompt={(payload) =>
            setPackedPrompt({ ...payload, at: (packedSeq.current += 1) })
          }
          onSendFileEdit={handleSendFileEdit}
        />
      ) : null}

      {/* Timeline 挂在整页这一层：它要盖住三栏。里面能看到全部会话（`sessions.sessions`），
          而左栏只摆今天——这个分工就是这一轮迭代的主轴。 */}
      {timelineOpen ? (
        <SessionTimeline
          sessions={sessions.sessions}
          selectedId={selectedId}
          forYou={forYou}
          today={today}
          onSelect={(sid) => {
            setTimelineOpen(false);
            openSession(sid);
          }}
          onClose={() => setTimelineOpen(false)}
        />
      ) : null}

      <EmployeeAvatarModal
        employee={avatarTarget}
        onClose={() => setAvatarTarget(null)}
        onSaved={() => {
          void sessions.reload();
        }}
      />

      {/* 会话内留背影保活配方模态浮层：按 sessionId 隔离挂载，切会话保活隐藏绝不串台 */}
      {Object.values(overlaysBySession).map((rec) => (
        <SessionRecipeOverlay
          key={rec.sessionId}
          boundSessionId={rec.sessionId}
          record={rec}
          visible={selectedId === rec.sessionId && !rec.minimized}
          sessionRunning={selectedId === rec.sessionId ? sessionRunning : false}
          onMinimize={minimizeSessionRecipeOverlay}
          onClose={closeSessionRecipeOverlay}
          onUpgradeToDesktop={handleUpgradeOverlayToDesktop}
          onSent={() => {
            void reload();
            void sessions.reload();
          }}
        />
      ))}
    </div>
  );
}
