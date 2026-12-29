/**
 * SessionTimeline — 用量日历与会话时间轴合一浮窗。
 *
 * 1. 首先展示月历网格（每天的词元用量 + 会话数，支持切换月份与刷新）；
 * 2. 点击任意日期单元格后，切换为左右分栏：
 *    - 左侧：按日期先后顺序竖排的日期单元格列表，随各类屏幕高度自适应展示 [n, n+3] 个（6~9 个）；
 *    - 右侧：聚焦展示该日期（或所选时间窗口）下的会话时间轴；
 * 3. 右上角提供多组 Tag 型关键词筛选框：按会话标题或用户自定义标题交叉筛选会话（AND 交集），允许跨日期。
 */

import {
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  type KeyboardEvent as ReactKeyboardEvent,
  type MouseEvent as ReactMouseEvent,
  type ReactNode,
} from 'react';
import { useTranslation } from 'react-i18next';
import { Virtuoso } from 'react-virtuoso';
import {
  CalendarCheck,
  CalendarDays,
  CalendarPlus,
  Check,
  ChevronDown,
  ChevronLeft,
  ChevronRight,
  ChevronUp,
  Clock,
  Copy,
  ExternalLink,
  FileText,
  Filter,
  Minus,
  Plus,
  RefreshCw,
  Search,
  Sparkles,
  Terminal,
  Trash2,
  User,
  X,
} from 'lucide-react';

import { deleteCalendarAffair, getCalendarAffairs, getTokenCalendar } from '@/api';
import type { CalendarAffairsResponse, TokenCalendarResponse } from '@/api/client';
import { isSessionRunningProjection } from '@/ontology/runtime';
import i18n from '@/i18n';
import type { ForYouState } from '@/hooks/useForYou';
import type { SessionTodayState } from '@/hooks/useSessionToday';
import {
  expandSessionGroupIds,
  getSessionGroupIds,
  type WorkbenchSession,
} from '@/hooks/useWorkbenchSessions';
import { useAppStore } from '@/stores/appStore';
import { stripTextQuoteBlocks } from '@/utils/textQuoteBlocks';
import { stripWebBridgeContext } from '@/utils/webBridgeContext';
import {
  computeVisibleDayCount,
  dayBounds,
  formatTokens,
  matchesSessionTitleTags,
  MIN_VISIBLE_DATE_CELLS,
  monthDaysList,
  monthMatrix,
  parseTagKeywords,
  shiftMonth,
  sliceVisibleDays,
  toDateKey,
} from './tokenCalendarUtils';

/** 日期与刻度跟界面语言走；不跟浏览器/系统语言走。 */
function locale(): string | undefined {
  return i18n.language || undefined;
}

const HOUR = 3_600_000;
const DAY = 24 * HOUR;

/**
 * 显式档位。
 * 「全部」不在这一组里——它是一个独立的状态（`fitAll`），跨度等于这台机器的全部历史。
 */
const SPAN_HOURS = [24, 72, 168, 720] as const;
const SPAN_KEYS = [
  'workbench.timeline.spans.24h',
  'workbench.timeline.spans.3d',
  'workbench.timeline.spans.7d',
  'workbench.timeline.spans.30d',
] as const;
/** 档位按钮上的短写法：24h / 3d / 7d / 30d，五个按钮在窄窗里也摆得下。 */
const SPAN_SHORT_KEYS = [
  'workbench.timeline.shortSpans.24h',
  'workbench.timeline.shortSpans.3d',
  'workbench.timeline.shortSpans.7d',
  'workbench.timeline.shortSpans.30d',
] as const;
const DEFAULT_SPAN_INDEX = 2;

/** 条最少 36px 宽：缩到再远也是清晰的一块横条。 */
const MIN_BAR_PX = 36;
/** 标题最宽 420px：保持简洁对齐，不铺满整屏。 */
const MAX_LABEL_PX = 420;
const PAD = 8;
const ROW_HEIGHT = 40;

/**
 * 右端留出的未来空白：占窗口宽度的比例，最多两天。
 */
const FUTURE_FRACTION = 0.08;
const FUTURE_MAX = 2 * DAY;

const WEEKDAY_KEYS = ['mon', 'tue', 'wed', 'thu', 'fri', 'sat', 'sun'] as const;

interface Lane {
  s: WorkbenchSession;
  start: number;
  last: number;
  noReply: boolean;
}

interface Block {
  heads: Lane[];
  kids: Lane[] | null;
  hidden: number;
  sortAt: number;
}

interface Tick {
  at: number;
  label: string;
  day: boolean;
}

function pad2(n: number): string {
  return String(n).padStart(2, '0');
}

function formatDuration(ms: number): string {
  const m = Math.max(1, Math.round(ms / 60_000));
  if (m < 60) return `${m}m`;
  if (m < 1440) return m % 60 ? `${Math.floor(m / 60)}h ${pad2(m % 60)}` : `${Math.floor(m / 60)}h`;
  return `${(Math.round(m / 144) / 10).toFixed(1)}d`;
}

function stamp(ms: number): string {
  return new Date(ms).toLocaleString(locale(), {
    month: 'short',
    day: 'numeric',
    hour: '2-digit',
    minute: '2-digit',
  });
}

function weekdayKeyOfDate(dateKey: string): (typeof WEEKDAY_KEYS)[number] {
  const [y, m, d] = dateKey.split('-').map(Number);
  const idx = (new Date(y, m - 1, d).getDay() + 6) % 7;
  return WEEKDAY_KEYS[idx];
}

/**
 * Worker 类的会话无需展开在 Timeline 中：它们是后台派出去的辅助执行会话，铺在时间轴上会
 * 严重干扰视觉并影响用户判断。人类主动分出的分支会话（`relation.kind === 'branch'`）照常展示。
 */
function isTimelineWorker(s: WorkbenchSession): boolean {
  return s.origin === 'worker' && s.relation?.kind !== 'branch';
}

/**
 * 会话铺成条：左端创建时刻，右端最后一句回复。没有回复时两端同点（画成空心条）。
 * 跳过 worker 类会话，避免后台派活淹没时间轴。
 */
function toLanes(sessions: WorkbenchSession[]): Lane[] {
  const seen = new Set<string>();
  const out: Lane[] = [];
  for (const s of sessions) {
    if (seen.has(s.session_id)) continue;
    seen.add(s.session_id);
    if (isTimelineWorker(s)) continue;
    const last = s.last_reply_at ?? s.created_at;
    const start = Math.min(s.created_at, last);
    out.push({ s, start, last, noReply: s.last_reply_at === null });
  }
  return out;
}

/**
 * 将窗口内的主会话与分支会话按创建时刻倒序排成块（worker 已在 `toLanes` 中过滤，不再展开）。
 */
function groupLanes(_all: Lane[], inWin: Lane[]): { blocks: Block[]; lanes: Lane[] } {
  const done = new Set<string>();
  const blocks: Block[] = [];
  for (const x of inWin) {
    const id = x.s.session_id;
    if (done.has(id)) continue;
    done.add(id);
    blocks.push({
      heads: [x],
      kids: null,
      hidden: 0,
      sortAt: x.start,
    });
  }
  blocks.sort((p, q) => q.sortAt - p.sortAt);
  return { blocks, lanes: blocks.flatMap((b) => b.heads) };
}

function ticksFor(start: number, end: number, span: number): Tick[] {
  const step =
    span <= 8 * HOUR
      ? HOUR
      : span <= 30 * HOUR
        ? 3 * HOUR
        : span <= 4 * DAY
          ? 12 * HOUR
          : span <= 12 * DAY
            ? DAY
            : span <= 40 * DAY
              ? 7 * DAY
              : span <= 130 * DAY
                ? 30 * DAY
                : 90 * DAY;
  const tz = new Date().getTimezoneOffset() * 60_000;
  const first =
    step >= DAY ? Math.ceil((start - tz) / step) * step + tz : Math.ceil(start / step) * step;
  const nowYear = new Date().getFullYear();
  const out: Tick[] = [];
  for (let t = first; t <= end; t += step) {
    const d = new Date(t);
    const at = (t - start) / span;
    const midnight = d.getHours() === 0 && d.getMinutes() === 0;
    const day = step >= DAY || midnight;
    const month = d.toLocaleDateString(locale(), { month: 'short' });
    const label =
      step >= 30 * DAY
        ? d.getFullYear() !== nowYear
          ? `${month} ${d.getFullYear()}`
          : month
        : day
          ? `${d.toLocaleDateString(locale(), { weekday: 'short' })} ${d.getDate()} ${month}`
          : `${pad2(d.getHours())}:00`;
    out.push({ at, label, day });
  }
  return out;
}

function spanIndexAt(span: number): number {
  let index = 0;
  SPAN_HOURS.forEach((h, i) => {
    if (h * HOUR <= span) index = i;
  });
  return index;
}

export interface SessionTimelineProps {
  sessions: WorkbenchSession[];
  selectedId: string | null;
  /** 哪几场挂着 For you（条上画一个小圆点）。 */
  forYou?: ForYouState;
  /** 今天捡回来的名单：条右侧的「+ Today / Remove」改的就是它。 */
  today: SessionTodayState;
  onSelect: (sessionId: string) => void;
  onClose: () => void;
  /** 可选初始选中日期（YYYY-MM-DD）；默认 null 即首先展示月历网格。 */
  initialDate?: string | null;
  /** 单日详情初始 Tab：'affairs'（默认优先聚焦完成事务）或 'timeline'（会话时间轴） */
  initialDetailTab?: 'affairs' | 'timeline';
}

export default function SessionTimeline({
  sessions,
  selectedId,
  forYou,
  today,
  onSelect,
  onClose,
  initialDate = null,
  initialDetailTab = 'affairs',
}: SessionTimelineProps) {
  const { t, i18n: i18nInst } = useTranslation();
  const isZh = i18nInst.language?.startsWith('zh');
  const showToast = useAppStore((s) => s.showToast);

  const todayKey = useMemo(() => toDateKey(new Date()), []);
  const [month, setMonth] = useState(() => (initialDate ? initialDate.slice(0, 7) : todayKey.slice(0, 7)));
  const [selectedDate, setSelectedDate] = useState<string | null>(initialDate);
  const [crossDateMode, setCrossDateMode] = useState(false);

  // Token calendar data
  const [calData, setCalData] = useState<TokenCalendarResponse | null>(null);
  const [calLoading, setCalLoading] = useState(false);
  const [calError, setCalError] = useState<string | null>(null);

  // Completed Affairs data & view states
  const [affairsData, setAffairsData] = useState<CalendarAffairsResponse | null>(null);
  const [affairsLoading, setAffairsLoading] = useState(false);
  const [detailTab, setDetailTab] = useState<'affairs' | 'timeline'>(initialDetailTab);
  const [affairQuery, setAffairQuery] = useState('');
  const [employeeFilter, setEmployeeFilter] = useState<string>('all');
  const [categoryFilter, setCategoryFilter] = useState<string>('all');
  const [cliGuideOpen, setCliGuideOpen] = useState(false);

  const fetchMonth = useCallback(async (m: string) => {
    setCalLoading(true);
    setAffairsLoading(true);
    setCalError(null);
    try {
      const tPromise = getTokenCalendar(m);
      const aPromise =
        typeof getCalendarAffairs === 'function'
          ? getCalendarAffairs({ month: m }).catch(() => null)
          : Promise.resolve(null);
      const [tRes, aRes] = await Promise.all([tPromise, aPromise]);
      setCalData(tRes);
      if (aRes) setAffairsData(aRes);
    } catch (e) {
      setCalError(e instanceof Error ? e.message : String(e));
    } finally {
      setCalLoading(false);
      setAffairsLoading(false);
    }
  }, []);

  const handleDeleteAffair = useCallback(
    async (id: string, date: string) => {
      if (!window.confirm(t('workbench.timeline.confirmDelete'))) return;
      try {
        await deleteCalendarAffair(id, date);
        showToast(t('workbench.timeline.deleteAffair') + ' OK', 'success');
        const updated = await getCalendarAffairs({ month });
        setAffairsData(updated);
      } catch (e) {
        showToast(e instanceof Error ? e.message : String(e), 'error');
      }
    },
    [month, showToast, t]
  );

  const handleCopyText = useCallback(
    async (text: string) => {
      try {
        await navigator.clipboard.writeText(text);
        showToast(t('workbench.timeline.copied'), 'success');
      } catch {
        showToast('Copy failed', 'error');
      }
    },
    [showToast, t]
  );

  useEffect(() => {
    void fetchMonth(month);
  }, [month, fetchMonth]);

  // Tag filter state
  const [filterTags, setFilterTags] = useState<string[]>([]);
  const [filterDraft, setFilterDraft] = useState('');
  const activeTags = useMemo(
    () => parseTagKeywords(filterTags, filterDraft),
    [filterTags, filterDraft]
  );

  const currentDayAffairs = useMemo(() => {
    if (!selectedDate || !affairsData) return [];
    return affairsData.items.filter((it) => it.date === selectedDate);
  }, [selectedDate, affairsData]);

  const filteredAffairs = useMemo(() => {
    let list = currentDayAffairs;
    if (employeeFilter !== 'all') {
      list = list.filter((it) => it.employee === employeeFilter);
    }
    if (categoryFilter !== 'all') {
      list = list.filter((it) => it.category === categoryFilter);
    }
    if (affairQuery.trim()) {
      const q = affairQuery.trim().toLowerCase();
      list = list.filter(
        (it) =>
          it.title.toLowerCase().includes(q) ||
          it.summary.toLowerCase().includes(q) ||
          it.tags.some((t) => t.toLowerCase().includes(q)) ||
          it.sessions.some((s) => s.toLowerCase().includes(q))
      );
    }
    return list;
  }, [currentDayAffairs, employeeFilter, categoryFilter, affairQuery]);

  // Left vertical date rail adaptive count (between n and n + 3)
  const dateRailListRef = useRef<HTMLDivElement>(null);
  const [visibleDayCount, setVisibleDayCount] = useState<number>(() =>
    computeVisibleDayCount(typeof window !== 'undefined' ? window.innerHeight - 180 : 500, MIN_VISIBLE_DATE_CELLS)
  );
  const [manualDayOffset, setManualDayOffset] = useState<number | null>(null);

  const splitView = selectedDate !== null || (activeTags.length > 0 && crossDateMode);

  useEffect(() => {
    if (!splitView) return;
    const el = dateRailListRef.current;
    const updateHeight = () => {
      const h = el?.clientHeight || (typeof window !== 'undefined' ? window.innerHeight - 180 : 500);
      setVisibleDayCount(computeVisibleDayCount(h, MIN_VISIBLE_DATE_CELLS));
    };
    updateHeight();
    if (typeof ResizeObserver !== 'undefined' && el) {
      const observer = new ResizeObserver(updateHeight);
      observer.observe(el);
      return () => observer.disconnect();
    }
    window.addEventListener('resize', updateHeight);
    return () => window.removeEventListener('resize', updateHeight);
  }, [splitView]);

  const [now, setNow] = useState(() => Date.now());
  const [spanIndex, setSpanIndex] = useState(DEFAULT_SPAN_INDEX);
  const [fitAll, setFitAll] = useState(false);
  /** 窗口右端；null = 跟着「现在」走。 */
  const [end, setEnd] = useState<number | null>(null);
  const [dragging, setDragging] = useState(false);
  /** Virtuoso 真正用来滚动的那个元素。滚轮、拖动都挂在它上面。 */
  const [scroller, setScroller] = useState<HTMLElement | null>(null);

  const draggedRef = useRef(false);

  useEffect(() => {
    const id = window.setInterval(() => setNow(Date.now()), 30_000);
    return () => window.clearInterval(id);
  }, []);

  /** 先按全部会话转成 Lane，再按多组 Tag 交叉筛选标题与用户自定义标题。 */
  const allLanes = useMemo(() => toLanes(sessions), [sessions]);
  const lanes = useMemo(
    () => (activeTags.length ? allLanes.filter((x) => matchesSessionTitleTags(x.s, activeTags)) : allLanes),
    [allLanes, activeTags]
  );

  const oldest = useMemo(
    () => (lanes.length ? lanes.reduce((m, x) => Math.min(m, x.start), now) : now - DAY),
    [lanes, now]
  );
  const newest = useMemo(
    () => (lanes.length ? lanes.reduce((m, x) => Math.max(m, x.last), 0) : now),
    [lanes, now]
  );
  const extent = Math.max(1, now - oldest);
  /** 数据窗口本身的宽度（不含右侧未来空白）。 */
  const baseSpan = fitAll ? Math.max(6 * HOUR, extent) : SPAN_HOURS[spanIndex] * HOUR;
  /** 右侧未来空白。选中非今天的历史单日且在 24h 档时不加未来空白，精准对齐当天 00:00~24:00。 */
  const isHistoricalSingleDay =
    selectedDate !== null && selectedDate !== todayKey && !fitAll && spanIndex === 0 && end !== null;
  const futurePad = isHistoricalSingleDay ? 0 : Math.min(baseSpan * FUTURE_FRACTION, FUTURE_MAX);
  const span = baseSpan + futurePad;
  const winEnd = (end ?? now) + futurePad;
  const winStart = winEnd - span;

  const [y, m] = month.split('-').map(Number);
  const weeks = useMemo(() => monthMatrix(month), [month]);
  const orderedMonthDays = useMemo(() => monthDaysList(month), [month]);
  const maxDayTokens = useMemo(() => {
    if (!calData?.days) return 0;
    let peak = 0;
    for (const [dKey, bucket] of Object.entries(calData.days)) {
      if (dKey.startsWith(month) && bucket && bucket.total > peak) {
        peak = bucket.total;
      }
    }
    return peak;
  }, [calData, month]);

  /** 按日期（YYYY-MM-DD）统计当前命中的会话数。 */
  const sessionCountByDate = useMemo(() => {
    const map = new Map<string, number>();
    const allCells = weeks.flat();
    for (const cell of allCells) {
      const { start, end: dayEnd } = dayBounds(cell.date);
      let count = 0;
      for (const x of lanes) {
        if (x.last >= start && x.start < dayEnd) {
          count += 1;
        }
      }
      map.set(cell.date, count);
    }
    return map;
  }, [weeks, lanes]);

  const daySlice = useMemo(
    () =>
      sliceVisibleDays(
        orderedMonthDays,
        selectedDate ?? (todayKey.startsWith(month) ? todayKey : orderedMonthDays[0]?.date ?? null),
        visibleDayCount,
        manualDayOffset
      ),
    [orderedMonthDays, selectedDate, todayKey, month, visibleDayCount, manualDayOffset]
  );

  /** 点击日期单元格：进入左竖排日期 + 右 Timeline 分栏，聚焦到所选日期；若已在左栏可见列表中则原地选中不跳动。 */
  const handleSelectDateCell = useCallback(
    (dateKey: string) => {
      const targetMonth = dateKey.slice(0, 7);
      if (targetMonth !== month) {
        setMonth(targetMonth);
        setManualDayOffset(null);
      } else if (splitView && daySlice.items.some((c) => c.date === dateKey)) {
        setManualDayOffset(daySlice.startIndex);
      } else {
        setManualDayOffset(null);
      }
      setSelectedDate(dateKey);
      setCrossDateMode(false);
      setFitAll(false);
      // 聚焦到所选这一天（24h 窗口）
      setSpanIndex(0);
      if (dateKey === todayKey) {
        setEnd(null);
      } else {
        const { end: dayEnd } = dayBounds(dateKey);
        setEnd(dayEnd);
      }
    },
    [daySlice.items, daySlice.startIndex, month, splitView, todayKey]
  );

  /** 开启跨日期全部命中模式。 */
  const activateCrossDate = useCallback(() => {
    setCrossDateMode(true);
    setSelectedDate(null);
    setFitAll(true);
    setEnd(null);
  }, []);

  /** 返回完整月历网格。 */
  const handleBackToCalendar = useCallback(() => {
    setSelectedDate(null);
    setCrossDateMode(false);
  }, []);

  /** Tag 输入框提交一个或多个词。 */
  const commitDraftTags = useCallback(
    (rawDraft: string) => {
      const parts = rawDraft
        .split(/[\s,，;；]+/)
        .map((s) => s.trim())
        .filter(Boolean);
      if (!parts.length) return;
      setFilterTags((prev) => parseTagKeywords([...prev, ...parts], ''));
      setFilterDraft('');
      // 输入筛选词时若尚未选中日期，自动展开跨日期 Timeline
      if (!selectedDate) {
        setCrossDateMode(true);
        setFitAll(true);
        setEnd(null);
      }
    },
    [selectedDate]
  );

  const handleFilterInputChange = (value: string) => {
    // 若用户输入了逗号或分号结尾，立即固化成胶囊
    if (/[,，;；]\s*$/.test(value)) {
      commitDraftTags(value);
      return;
    }
    setFilterDraft(value);
    if (value.trim() && !selectedDate) {
      setCrossDateMode(true);
      setFitAll(true);
      setEnd(null);
    }
  };

  const handleFilterKeyDown = (e: ReactKeyboardEvent<HTMLInputElement>) => {
    if (e.key === 'Enter') {
      e.preventDefault();
      if (filterDraft.trim()) {
        commitDraftTags(filterDraft);
      }
    } else if (e.key === 'Backspace' && !filterDraft && filterTags.length > 0) {
      e.preventDefault();
      setFilterTags((prev) => prev.slice(0, -1));
    }
  };

  const removeFilterTag = (tagToRemove: string) => {
    setFilterTags((prev) => prev.filter((tItem) => tItem !== tagToRemove));
  };

  const clearAllFilterTags = () => {
    setFilterTags([]);
    setFilterDraft('');
    if (!selectedDate) {
      setCrossDateMode(false);
    }
  };

  const clampEnd = useCallback(
    (value: number, size: number) => {
      if (size >= extent) return now;
      return Math.max(oldest, Math.min(now + size, value));
    },
    [extent, now, oldest]
  );

  const leaveAll = useCallback(
    (size: number) => {
      if (!fitAll) return;
      setFitAll(false);
      setSpanIndex(spanIndexAt(size));
    },
    [fitAll]
  );

  const pan = useCallback(
    (dir: number) => {
      const size = fitAll ? SPAN_HOURS[spanIndexAt(baseSpan)] * HOUR : baseSpan;
      if (fitAll) leaveAll(baseSpan);
      const base = end ?? now;
      setEnd(clampEnd(base + dir * size, size));
    },
    [baseSpan, clampEnd, end, fitAll, leaveAll, now]
  );

  const zoom = useCallback(
    (d: number) => {
      if (fitAll) {
        if (d > 0) return;
        leaveAll(Math.max(1, extent - 1));
        return;
      }
      setSpanIndex((i) => Math.min(SPAN_HOURS.length - 1, Math.max(0, i + d)));
    },
    [extent, fitAll, leaveAll]
  );

  const chooseSpan = useCallback((index: number) => {
    setFitAll(false);
    setSpanIndex(index);
  }, []);

  const fitEverything = useCallback(() => {
    setFitAll(true);
    setEnd(null);
  }, []);

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      const target = e.target as HTMLElement | null;
      const inInput =
        target &&
        (target.tagName === 'INPUT' || target.tagName === 'TEXTAREA' || target.isContentEditable);
      if (e.key === 'Escape') {
        e.preventDefault();
        onClose();
        return;
      }
      if (inInput || !splitView) return;
      if (e.key === '-' || e.key === '_') {
        e.preventDefault();
        zoom(1);
      } else if (e.key === '+' || e.key === '=') {
        e.preventDefault();
        zoom(-1);
      } else if (e.key === 'ArrowLeft') {
        e.preventDefault();
        pan(-1);
      } else if (e.key === 'ArrowRight') {
        e.preventDefault();
        pan(1);
      }
    };
    document.addEventListener('keydown', onKey);
    return () => document.removeEventListener('keydown', onKey);
  }, [onClose, pan, splitView, zoom]);

  /** 滚轮只拦 shift / 横向滚动；ctrl/cmd 留给浏览器缩放与触控板捏合。 */
  useEffect(() => {
    if (!scroller) return;
    const onWheel = (e: WheelEvent) => {
      if (e.ctrlKey || e.metaKey) return;
      const dx = e.shiftKey ? e.deltaY : e.deltaX;
      if (!dx) return;
      e.preventDefault();
      const size = fitAll ? SPAN_HOURS[spanIndexAt(baseSpan)] * HOUR : baseSpan;
      if (fitAll) leaveAll(baseSpan);
      const base = end ?? now;
      setEnd(clampEnd(base + (dx / 600) * (size / 8), size));
    };
    scroller.addEventListener('wheel', onWheel, { passive: false });
    return () => scroller.removeEventListener('wheel', onWheel);
  }, [baseSpan, clampEnd, end, fitAll, leaveAll, now, scroller]);

  /** 轨道区按住左右拖：时间跟着鼠标走；动了超过 4px 就不再当成点击那一条。 */
  useEffect(() => {
    if (!scroller) return;
    const onDown = (e: MouseEvent) => {
      if (e.button !== 0) return;
      if ((e.target as HTMLElement).closest('[data-lane-action]')) return;
      const size = fitAll ? SPAN_HOURS[spanIndexAt(baseSpan)] * HOUR : baseSpan;
      if (fitAll) leaveAll(baseSpan);
      const startX = e.clientX;
      const startEnd = end ?? now;
      const pw = Math.max(80, scroller.clientWidth);
      let moved = false;
      draggedRef.current = false;
      setDragging(true);

      const move = (ev: MouseEvent) => {
        const dx = ev.clientX - startX;
        if (Math.abs(dx) > 4) moved = true;
        if (!moved) return;
        draggedRef.current = true;
        setEnd(clampEnd(startEnd - (dx / pw) * size, size));
      };
      const up = () => {
        document.removeEventListener('mousemove', move);
        document.removeEventListener('mouseup', up);
        setDragging(false);
        window.setTimeout(() => {
          draggedRef.current = false;
        }, 0);
      };
      document.addEventListener('mousemove', move);
      document.addEventListener('mouseup', up);
    };
    scroller.addEventListener('mousedown', onDown);
    return () => scroller.removeEventListener('mousedown', onDown);
  }, [baseSpan, clampEnd, end, fitAll, leaveAll, now, scroller]);

  const inWin = useMemo(() => {
    if (crossDateMode && activeTags.length > 0 && fitAll) {
      return lanes;
    }
    return lanes.filter((x) => x.last >= winStart && x.start <= winEnd);
  }, [activeTags.length, crossDateMode, fitAll, lanes, winEnd, winStart]);

  const { blocks, lanes: shownLanes } = useMemo(
    () => groupLanes(allLanes, inWin),
    [allLanes, inWin]
  );
  const ticks = useMemo(() => ticksFor(winStart, winEnd, span), [span, winEnd, winStart]);
  const nowAt = (now - winStart) / span;

  const trackRef = useRef<HTMLDivElement>(null);
  const thumbAt = useMemo(() => {
    const l = Math.max(0, Math.min(1, (winStart - oldest) / extent));
    const r = Math.max(0, Math.min(1, (winEnd - oldest) / extent));
    return { l, w: Math.max(r - l, 0) };
  }, [extent, oldest, winEnd, winStart]);

  const onThumbDown = (e: ReactMouseEvent<HTMLDivElement>) => {
    if (e.button !== 0) return;
    e.stopPropagation();
    e.preventDefault();
    const size = fitAll ? SPAN_HOURS[spanIndexAt(baseSpan)] * HOUR : baseSpan;
    if (fitAll) leaveAll(baseSpan);
    const track = trackRef.current;
    if (!track) return;
    const rect = track.getBoundingClientRect();
    const startX = e.clientX;
    const startEnd = end ?? now;
    const k = extent / Math.max(40, rect.width);
    setDragging(true);
    const move = (ev: MouseEvent) => {
      setEnd(clampEnd(startEnd + (ev.clientX - startX) * k, size));
    };
    const up = () => {
      document.removeEventListener('mousemove', move);
      document.removeEventListener('mouseup', up);
      setDragging(false);
    };
    document.addEventListener('mousemove', move);
    document.addEventListener('mouseup', up);
  };

  const onTrackDown = (e: ReactMouseEvent<HTMLDivElement>) => {
    if ((e.target as HTMLElement).closest('[data-thumb]')) return;
    const rect = e.currentTarget.getBoundingClientRect();
    const at = (e.clientX - rect.left) / Math.max(1, rect.width);
    const dir = at < thumbAt.l ? -1 : 1;
    const size = fitAll ? SPAN_HOURS[spanIndexAt(baseSpan)] * HOUR : baseSpan;
    if (fitAll) leaveAll(baseSpan);
    setEnd(clampEnd((end ?? now) + dir * size, size));
  };

  const pickedGroupIds = useMemo(() => {
    const seeds = new Set<string>(today.picked);
    for (const s of sessions) {
      if (today.isPicked(s.session_id)) seeds.add(s.session_id);
    }
    return expandSessionGroupIds(sessions, seeds);
  }, [sessions, today]);

  const isGroupPicked = useCallback(
    (sid: string) => pickedGroupIds.has(sid) || today.isPicked(sid),
    [pickedGroupIds, today]
  );

  const toggleToday = async (sid: string) => {
    try {
      const groupIds = getSessionGroupIds(sessions, sid);
      const pickedInGroup = groupIds.filter(
        (id) => today.isPicked(id) || today.picked.includes(id)
      );
      if (pickedInGroup.length > 0 && !pickedInGroup.includes(sid)) {
        for (const id of pickedInGroup) {
          await today.toggle(id);
        }
      } else {
        await today.toggle(sid);
      }
    } catch (err) {
      showToast(
        err instanceof Error ? err.message : t('workbench.errors.todaySaveFailedPlain'),
        'error'
      );
    }
  };

  const selectLane = useCallback(
    (sid: string) => {
      if (draggedRef.current) return;
      onSelect(sid);
    },
    [onSelect]
  );

  const forYouCount = shownLanes.filter((x) => forYou?.infoOf(x.s.session_id)).length;
  const runningCount = shownLanes.filter((x) => isSessionRunningProjection(x.s)).length;
  const spanLabel = fitAll ? t('workbench.timeline.everything') : t(SPAN_KEYS[spanIndex]);
  const timelineListComponents = useMemo(
    () => ({
      Header: () => <div className="h-1.5" />,
      Footer: () => <div className="h-6" />,
    }),
    []
  );

  const laneTitle = (x: Lane, hidden: number): string => {
    const s = x.s;
    const duration = x.noReply ? t('workbench.timeline.noReply') : formatDuration(x.last - x.start);
    return [
      s.title,
      `${t('workbench.timeline.started', { time: stamp(x.start) })} · ${
        x.noReply
          ? t('workbench.timeline.noReply')
          : t('workbench.timeline.lastReply', { time: stamp(x.last) })
      } · ${duration}`,
      [
        s.family,
        s.in_tmux ? t('workbench.timeline.openInTmux') : '',
        s.origin === 'worker' ? t('workbench.timeline.workerOf') : '',
        isGroupPicked(s.session_id) ? t('workbench.timeline.addedToday') : '',
        hidden ? t('workbench.timeline.hiddenWorkers', { count: hidden }) : '',
      ]
        .filter(Boolean)
        .join(' · '),
    ].join('\n');
  };

  const shiftDayWindow = useCallback(
    (delta: number) => {
      setManualDayOffset((cur) => {
        const base = cur ?? daySlice.startIndex;
        const maxStart = Math.max(0, orderedMonthDays.length - visibleDayCount);
        return Math.max(0, Math.min(maxStart, base + delta));
      });
    },
    [daySlice.startIndex, orderedMonthDays.length, visibleDayCount]
  );

  void newest;

  return (
    <div
      role="dialog"
      aria-modal="true"
      aria-label={t('workbench.timeline.title')}
      data-testid="session-timeline"
      className="fixed inset-0 z-[80] flex p-4"
    >
      <div className="absolute inset-0 bg-black/50" onClick={onClose} />
      <div className="relative flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden rounded-[12px] border border-border-strong bg-bg-primary shadow-[0_20px_60px_rgba(0,0,0,0.5)]">
        {/* 顶栏：左侧月份导航 + 当月总量 + 刷新；右上角多组 Tag 筛选框 + 关闭按钮 */}
        <div className="flex min-h-[48px] shrink-0 flex-wrap items-center gap-2 border-b border-border-color px-3.5 py-1.5">
          <div className="flex items-center gap-1.5">
            {splitView ? (
              <button
                type="button"
                data-testid="timeline-back-calendar"
                onClick={handleBackToCalendar}
                className="mr-1 inline-flex h-7 items-center gap-1 rounded-[6px] border border-border-color bg-bg-secondary px-2 text-[12px] text-text-secondary transition-colors hover:bg-bg-hover hover:text-text-primary"
                title={t('workbench.timeline.backToCalendar')}
              >
                <CalendarDays size={13} strokeWidth={1.5} />
                <span>{t('workbench.timeline.backToCalendar')}</span>
              </button>
            ) : (
              <CalendarDays size={15} strokeWidth={1.5} className="shrink-0 text-text-muted" />
            )}

            <button
              type="button"
              data-testid="calendar-prev-month"
              onClick={() => {
                setMonth((cur) => shiftMonth(cur, -1));
                setManualDayOffset(null);
              }}
              aria-label={t('tokenCalendar.prevMonth')}
              className="flex h-7 w-7 items-center justify-center rounded-[6px] border border-border-color text-text-secondary transition-colors hover:bg-bg-hover hover:text-text-primary"
            >
              <ChevronLeft size={15} />
            </button>
            <span
              data-testid="calendar-month-label"
              className="min-w-[6.5em] text-center text-[13px] font-semibold text-text-primary"
            >
              {t('tokenCalendar.monthLabel', {
                year: y,
                month: m,
                month2: String(m).padStart(2, '0'),
              })}
            </span>
            <button
              type="button"
              data-testid="calendar-next-month"
              onClick={() => {
                setMonth((cur) => shiftMonth(cur, 1));
                setManualDayOffset(null);
              }}
              aria-label={t('tokenCalendar.nextMonth')}
              className="flex h-7 w-7 items-center justify-center rounded-[6px] border border-border-color text-text-secondary transition-colors hover:bg-bg-hover hover:text-text-primary"
            >
              <ChevronRight size={15} />
            </button>

            {/* 单行精炼月度 KPI 指标带：去重并消除数值粘连与绿色胶囊噪音 */}
            <div className="ml-2 flex flex-wrap items-center gap-x-3 gap-y-1 border-l border-border-color pl-3 text-[12px] text-text-secondary">
              <span className="inline-flex items-baseline gap-1.5" data-testid="calendar-month-total">
                <span className="text-text-muted">{t('tokenCalendar.monthTotal')}</span>
                <strong className="font-mono text-[13px] font-semibold tabular-nums text-text-primary">
                  {calData ? formatTokens(calData.month_total.total) : '—'}
                </strong>
                {calData && calData.month_total.total > 0 ? (
                  <span className="font-mono text-[11px] tabular-nums text-text-muted">
                    ({t('tokenCalendar.inputShort')} {formatTokens(calData.month_total.input)} ·{' '}
                    {t('tokenCalendar.outputShort')} {formatTokens(calData.month_total.output)})
                  </span>
                ) : null}
              </span>

              {affairsData && affairsData.summary.total_affairs > 0 ? (
                <>
                  <span aria-hidden className="text-text-dim">·</span>
                  <span
                    data-testid="month-affairs-badge"
                    className="inline-flex items-baseline gap-1 text-[12px] text-text-muted"
                  >
                    <span>{t('workbench.timeline.monthAffairsTotal')}</span>
                    <strong className="font-mono text-[12.5px] font-semibold tabular-nums text-text-primary">
                      {affairsData.summary.total_affairs}
                    </strong>
                  </span>
                  <span aria-hidden className="text-text-dim">·</span>
                  <span className="hidden items-baseline gap-1 text-[12px] text-text-muted lg:inline-flex">
                    <span>{t('workbench.timeline.productiveDays')}</span>
                    <strong className="font-mono text-[12.5px] font-semibold tabular-nums text-text-primary">
                      {affairsData.summary.active_days}
                    </strong>
                  </span>
                </>
              ) : null}
            </div>

            <button
              type="button"
              data-testid="calendar-refresh"
              onClick={() => void fetchMonth(month)}
              disabled={calLoading}
              title={t('tokenCalendar.refresh')}
              aria-label={t('tokenCalendar.refresh')}
              className="flex h-7 w-7 items-center justify-center rounded-[6px] text-text-muted transition-colors hover:bg-bg-hover hover:text-text-primary disabled:opacity-50"
            >
              <RefreshCw size={13} className={calLoading ? 'cs-spin' : ''} />
            </button>
          </div>

          {/* 右上角：多组 Tag 型关键词交叉筛选输入框 + 关闭按钮 */}
          <div className="ml-auto flex min-w-0 flex-1 items-center justify-end gap-2">
            <div
              data-testid="timeline-tag-filter"
              className="flex min-h-[30px] w-full max-w-[460px] flex-wrap items-center gap-1 rounded-[8px] border border-border-color bg-bg-secondary px-2 py-0.5 text-[12px] focus-within:border-border-strong"
            >
              <Search size={13} strokeWidth={1.5} className="shrink-0 text-text-muted" />
              {filterTags.map((tag) => (
                <span
                  key={tag}
                  data-testid="timeline-filter-tag"
                  className="inline-flex h-5 items-center gap-1 rounded-[4px] border border-border-color bg-bg-active px-1.5 text-[11px] font-medium text-text-primary"
                >
                  <span>{tag}</span>
                  <button
                    type="button"
                    onClick={() => removeFilterTag(tag)}
                    aria-label={t('workbench.timeline.removeTag', { tag })}
                    className="text-text-muted hover:text-text-primary"
                  >
                    <X size={11} />
                  </button>
                </span>
              ))}
              <input
                type="text"
                data-testid="timeline-filter-input"
                value={filterDraft}
                onChange={(e) => handleFilterInputChange(e.target.value)}
                onKeyDown={handleFilterKeyDown}
                onBlur={() => {
                  if (filterDraft.trim()) commitDraftTags(filterDraft);
                }}
                placeholder={
                  filterTags.length ? '' : t('workbench.timeline.filterPlaceholder')
                }
                className="min-w-[120px] flex-1 bg-transparent py-0.5 text-[12px] text-text-primary placeholder:text-text-muted focus:outline-none"
              />
              {activeTags.length > 0 ? (
                <button
                  type="button"
                  data-testid="timeline-filter-clear"
                  onClick={clearAllFilterTags}
                  title={t('workbench.timeline.clearFilter')}
                  aria-label={t('workbench.timeline.clearFilter')}
                  className="flex h-5 w-5 shrink-0 items-center justify-center rounded text-text-muted hover:bg-bg-hover hover:text-text-primary"
                >
                  <X size={12} />
                </button>
              ) : null}
            </div>

            <HeaderButton
              testId="timeline-close"
              label={t('workbench.timeline.close')}
              onClick={onClose}
            >
              <X size={16} />
            </HeaderButton>
          </div>
        </div>

        {(calLoading || affairsLoading) ? (
          <div className="cs-cal-progress shrink-0">
            <div className="cs-cal-progress-bar" />
          </div>
        ) : null}
        {calError ? (
          <div className="cs-cal-error shrink-0 px-3.5 py-1.5">
            {t('tokenCalendar.error', { error: calError })}{' '}
            <button type="button" className="cs-cal-retry" onClick={() => void fetchMonth(month)}>
              {t('tokenCalendar.retry')}
            </button>
          </div>
        ) : null}

        {/* 主体区：首先展示大日历网格；点击日期或输入筛选词后变为左竖排日期 + 右 Timeline */}
        {!splitView ? (
          <div
            data-testid="timeline-calendar-grid"
            className="flex min-h-0 flex-1 flex-col justify-between gap-2.5 overflow-auto p-4"
          >
            {/* 7 列月历网格：靠底色明暗（bg-card vs bg-secondary）、字号对比与留白区分层次，格内不画任何分割线或进度条 */}
            <div
              className="grid min-h-0 flex-1 grid-cols-7 gap-2"
              style={{ gridTemplateRows: `24px repeat(${weeks.length}, minmax(88px, 1fr))` }}
            >
              {WEEKDAY_KEYS.map((k) => (
                <div
                  key={k}
                  className="flex items-center px-3 text-[12px] font-medium text-text-muted"
                >
                  {t(`tokenCalendar.weekday.${k}`)}
                </div>
              ))}
              {weeks.flat().map((cell) => {
                const bucket = calData?.days[cell.date];
                const hasTokens = Boolean(bucket && bucket.total > 0);
                const daySessionCount = sessionCountByDate.get(cell.date) ?? 0;
                const affairDay = affairsData?.by_date[cell.date];
                const dayAffairCount = affairDay?.count ?? 0;
                const hasActivity = hasTokens || daySessionCount > 0 || dayAffairCount > 0;
                const isToday = cell.date === todayKey;
                const heatLevel =
                  !cell.inMonth || !hasTokens || !bucket || maxDayTokens <= 0
                    ? 0
                    : bucket.total / maxDayTokens >= 0.66
                      ? 3
                      : bucket.total / maxDayTokens >= 0.3
                        ? 2
                        : 1;

                return (
                  <button
                    key={cell.date}
                    type="button"
                    data-testid={`calendar-cell-${cell.date}`}
                    data-date={cell.date}
                    data-active={hasActivity ? 'true' : 'false'}
                    data-heat={heatLevel}
                    onClick={() => handleSelectDateCell(cell.date)}
                    title={
                      bucket
                        ? t('tokenCalendar.cellTooltip', {
                            input: formatTokens(bucket.input),
                            output: formatTokens(bucket.output),
                            cacheCreation: formatTokens(bucket.cache_creation),
                            cacheRead: formatTokens(bucket.cache_read),
                          })
                        : undefined
                    }
                    className={`tl-cal-cell group flex min-h-0 flex-col justify-between rounded-[10px] border px-3 py-2.5 text-left transition-colors ${
                      !cell.inMonth
                        ? 'border-transparent bg-transparent opacity-30 hover:bg-bg-secondary hover:opacity-55'
                        : isToday
                          ? 'border-accent-primary bg-bg-card hover:bg-bg-hover'
                          : hasActivity
                            ? 'border-border-color bg-bg-card hover:border-border-strong'
                            : 'border-transparent bg-bg-secondary hover:border-border-color hover:bg-bg-hover'
                    }`}
                  >
                    {/* 顶行：左上等宽日期 + 今日标识；右上克制文字型事务数与场次（去高饱和绿胶囊） */}
                    <div className="flex w-full items-center justify-between gap-1.5">
                      <div className="flex items-center gap-1.5">
                        <span
                          className={`font-mono text-[12.5px] tabular-nums ${
                            isToday
                              ? 'font-semibold text-accent-primary'
                              : cell.inMonth && hasActivity
                                ? 'font-medium text-text-secondary'
                                : 'text-text-dim'
                          }`}
                        >
                          {cell.day}
                        </span>
                        {isToday ? (
                          <span className="rounded-[4px] bg-accent-primary-10 px-1 py-[1px] text-[10px] font-medium leading-none text-accent-primary">
                            {t('workbench.timeline.todayShort')}
                          </span>
                        ) : null}
                      </div>

                      {cell.inMonth ? (
                        <div className="flex items-center gap-2">
                          {dayAffairCount > 0 ? (
                            <span
                              data-testid={`affairs-badge-${cell.date}`}
                              className="inline-flex items-center gap-0.5 font-mono text-[11px] font-medium tabular-nums text-accent-primary"
                            >
                              <Check size={10} strokeWidth={2.4} />
                              <span>{dayAffairCount}</span>
                            </span>
                          ) : null}
                          {daySessionCount > 0 ? (
                            <span className="font-mono text-[11px] tabular-nums text-text-muted">
                              {t('workbench.timeline.daySessionsCount', { count: daySessionCount })}
                            </span>
                          ) : null}
                        </div>
                      ) : null}
                    </div>

                    {/* 中间行：本月当日事务微缩标题（无前缀圆点噪音，保持清爽左齐） */}
                    {cell.inMonth && affairDay && affairDay.previews && affairDay.previews.length > 0 ? (
                      <div className="my-1 flex flex-col gap-0.5 overflow-hidden">
                        {affairDay.previews.slice(0, 2).map((pv, i) => (
                          <div
                            key={i}
                            className="truncate font-sans text-[11px] leading-[1.35] text-text-secondary group-hover:text-text-primary"
                            title={pv}
                          >
                            {pv}
                          </div>
                        ))}
                      </div>
                    ) : null}

                    {/* 底行：仅在有 token 用量时展示大字总量 + 淡字入/出 */}
                    {cell.inMonth && hasTokens && bucket ? (
                      <div className="flex w-full flex-col gap-0.5">
                        <span className="font-mono text-[16px] font-semibold leading-none tracking-tight tabular-nums text-text-primary">
                          {formatTokens(bucket.total)}
                        </span>
                        <span className="truncate font-mono text-[10.5px] tabular-nums text-text-muted">
                          {t('tokenCalendar.inputShort')} {formatTokens(bucket.input)} ·{' '}
                          {t('tokenCalendar.outputShort')} {formatTokens(bucket.output)}
                        </span>
                      </div>
                    ) : null}
                  </button>
                );
              })}
            </div>

            <div className="flex shrink-0 flex-wrap items-center justify-between gap-2 text-[11.5px] text-text-muted">
              <span>{t('workbench.timeline.clickDayHint')}</span>
              <div className="flex items-center gap-3">
                <div className="hidden items-center gap-1.5 text-[11px] text-text-dim sm:flex">
                  <span>{isZh ? '低' : 'Less'}</span>
                  <span className="tl-cal-heat-swatch bg-bg-secondary" />
                  <span className="tl-cal-heat-swatch" style={{ background: 'var(--cal-heat-1)' }} />
                  <span className="tl-cal-heat-swatch" style={{ background: 'var(--cal-heat-2)' }} />
                  <span className="tl-cal-heat-swatch" style={{ background: 'var(--cal-heat-3)' }} />
                  <span>{isZh ? '高' : 'More'}</span>
                </div>
                {activeTags.length > 0 ? (
                  <button
                    type="button"
                    onClick={activateCrossDate}
                    className="font-medium text-accent-primary hover:underline"
                  >
                    {t('workbench.timeline.crossDateCount', { count: lanes.length })} →
                  </button>
                ) : null}
              </div>
            </div>
          </div>
        ) : (
          <div className="flex min-h-0 flex-1 overflow-hidden">
            {/* 左侧栏：竖排顺序排列的日期，至少展示 n 个、最多展示 n+3 个 */}
            <aside
              data-testid="timeline-date-rail"
              onWheel={(e) => {
                if (Math.abs(e.deltaY) < 4) return;
                e.preventDefault();
                shiftDayWindow(e.deltaY > 0 ? 1 : -1);
              }}
              className="flex min-h-0 w-[216px] shrink-0 flex-col overflow-hidden border-r border-border-color bg-bg-secondary p-2"
            >
              {activeTags.length > 0 ? (
                <button
                  type="button"
                  data-testid="timeline-cross-date"
                  aria-pressed={crossDateMode}
                  onClick={activateCrossDate}
                  className={`mb-1.5 flex shrink-0 items-center justify-between rounded-[8px] border px-2.5 py-1.5 text-[12px] transition-colors ${
                    crossDateMode
                      ? 'border-[var(--sel-border)] bg-[var(--sel-bg)] font-semibold text-text-primary'
                      : 'border-transparent bg-bg-primary text-text-secondary hover:bg-bg-hover'
                  }`}
                >
                  <span>{t('workbench.timeline.crossDateAll')}</span>
                  <span className="font-mono text-[11px]">{lanes.length}</span>
                </button>
              ) : null}

              <button
                type="button"
                data-testid="timeline-days-prev"
                disabled={!daySlice.canPrev}
                onClick={() => shiftDayWindow(-1)}
                aria-label={t('workbench.timeline.prevDays')}
                className="mb-1 flex h-6 shrink-0 items-center justify-center rounded-[6px] text-text-muted transition-colors hover:bg-bg-hover hover:text-text-primary disabled:opacity-30"
              >
                <ChevronUp size={14} />
              </button>

              <div
                ref={dateRailListRef}
                data-testid="timeline-date-rail-list"
                data-visible-count={daySlice.items.length}
                className="flex min-h-0 flex-1 flex-col gap-1.5 overflow-hidden"
              >
                {daySlice.items.map((cell) => {
                  const bucket = calData?.days[cell.date];
                  const hasTokens = Boolean(bucket && bucket.total > 0);
                  const isSelected = !crossDateMode && selectedDate === cell.date;
                  const isToday = cell.date === todayKey;
                  const wk = weekdayKeyOfDate(cell.date);
                  const sessionCount = sessionCountByDate.get(cell.date) ?? 0;
                  const affairDay = affairsData?.by_date[cell.date];
                  const dayAffairCount = affairDay?.count ?? 0;
                  return (
                    <button
                      key={cell.date}
                      type="button"
                      data-testid="timeline-day-cell"
                      data-date={cell.date}
                      aria-pressed={isSelected}
                      onClick={() => handleSelectDateCell(cell.date)}
                      title={
                        bucket
                          ? t('tokenCalendar.cellTooltip', {
                              input: formatTokens(bucket.input),
                              output: formatTokens(bucket.output),
                              cacheCreation: formatTokens(bucket.cache_creation),
                              cacheRead: formatTokens(bucket.cache_read),
                            })
                          : undefined
                      }
                      className={`flex min-h-[46px] flex-1 flex-col justify-between rounded-[7px] border px-2.5 py-1.5 text-left transition-colors ${
                        isSelected
                          ? 'border-[var(--sel-border)] bg-[var(--sel-bg)] text-text-primary'
                          : isToday
                            ? 'border-accent-primary-border bg-bg-card text-text-primary hover:bg-bg-hover'
                            : hasTokens || sessionCount > 0 || dayAffairCount > 0
                              ? 'border-transparent bg-bg-card text-text-secondary hover:border-border-color hover:bg-bg-hover hover:text-text-primary'
                              : 'border-transparent bg-transparent text-text-muted hover:bg-bg-hover hover:text-text-secondary'
                      }`}
                    >
                      <div className="flex w-full items-center justify-between gap-1 text-[11.5px]">
                        <span className="font-mono font-medium tabular-nums">
                          {cell.date.slice(5)}{' '}
                          <span className="font-sans text-[11px] font-normal text-text-muted">
                            {t(`tokenCalendar.weekday.${wk}`)}
                          </span>
                        </span>
                        <div className="flex items-center gap-1.5">
                          {dayAffairCount > 0 ? (
                            <span className="inline-flex items-center gap-0.5 font-mono text-[10.5px] font-medium tabular-nums text-accent-primary">
                              <Check size={9} strokeWidth={2.4} />
                              <span>{dayAffairCount}</span>
                            </span>
                          ) : null}
                          {sessionCount > 0 ? (
                            <span className="font-mono text-[10.5px] tabular-nums text-text-muted">
                              {t('workbench.timeline.daySessionsCount', { count: sessionCount })}
                            </span>
                          ) : null}
                        </div>
                      </div>
                      {hasTokens && bucket ? (
                        <div className="flex items-baseline justify-between gap-1">
                          <span className="font-mono text-[13.5px] font-semibold tabular-nums text-text-primary">
                            {formatTokens(bucket.total)}
                          </span>
                          <span className="truncate font-mono text-[10px] tabular-nums text-text-muted">
                            {t('tokenCalendar.inputShort')} {formatTokens(bucket.input)} ·{' '}
                            {t('tokenCalendar.outputShort')} {formatTokens(bucket.output)}
                          </span>
                        </div>
                      ) : null}
                    </button>
                  );
                })}
              </div>

              <button
                type="button"
                data-testid="timeline-days-next"
                disabled={!daySlice.canNext}
                onClick={() => shiftDayWindow(1)}
                aria-label={t('workbench.timeline.nextDays')}
                className="mt-1 flex h-6 shrink-0 items-center justify-center rounded-[6px] text-text-muted transition-colors hover:bg-bg-hover hover:text-text-primary disabled:opacity-30"
              >
                <ChevronDown size={14} />
              </button>
            </aside>

            {/* 右侧栏：已完成事务与会话时间轴双视图 */}
            <div data-testid="timeline-pane" className="flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden bg-bg-primary">
              {/* 顶栏 Tab 视图切换 */}
              <div className="flex h-10 shrink-0 items-center justify-between border-b border-border-color bg-bg-secondary px-3">
                <div className="flex items-center gap-1.5">
                  <button
                    type="button"
                    data-testid="tab-affairs"
                    onClick={() => setDetailTab('affairs')}
                    className={`flex h-7 items-center gap-1.5 rounded-[6px] px-2.5 text-[12px] font-medium transition-colors ${
                      detailTab === 'affairs'
                        ? 'border border-[var(--sel-border)] bg-[var(--sel-bg)] text-text-primary'
                        : 'border border-transparent text-text-muted hover:bg-bg-hover hover:text-text-secondary'
                    }`}
                  >
                    <CalendarCheck size={13} strokeWidth={1.75} />
                    <span>{t('workbench.timeline.tabAffairs')}</span>
                    {currentDayAffairs.length > 0 ? (
                      <span className="rounded-full bg-accent-primary-20 px-1.5 py-0.2 text-[10px] font-semibold text-accent-primary">
                        {currentDayAffairs.length}
                      </span>
                    ) : null}
                  </button>

                  <button
                    type="button"
                    data-testid="tab-timeline"
                    onClick={() => setDetailTab('timeline')}
                    className={`flex h-7 items-center gap-1.5 rounded-[6px] px-2.5 text-[12px] font-medium transition-colors ${
                      detailTab === 'timeline'
                        ? 'border border-[var(--sel-border)] bg-[var(--sel-bg)] text-text-primary'
                        : 'border border-transparent text-text-muted hover:bg-bg-hover hover:text-text-secondary'
                    }`}
                  >
                    <Clock size={13} strokeWidth={1.75} />
                    <span>{t('workbench.timeline.tabTimeline')}</span>
                  </button>
                </div>

                {detailTab === 'affairs' ? (
                  <button
                    type="button"
                    onClick={() => setCliGuideOpen((v) => !v)}
                    className={`flex h-7 items-center gap-1.5 rounded-[6px] border px-2 text-[12px] transition-colors ${
                      cliGuideOpen
                        ? 'border-[var(--sel-border)] bg-[var(--sel-bg)] text-text-primary'
                        : 'border-border-color bg-bg-card text-text-muted hover:bg-bg-hover hover:text-text-primary'
                    }`}
                    title={t('workbench.timeline.cliGuideTitle')}
                  >
                    <Terminal size={12} strokeWidth={1.5} />
                    <span>{t('workbench.timeline.cliGuideTitle')}</span>
                    <ChevronDown size={12} className={`transition-transform duration-200 ${cliGuideOpen ? 'rotate-180' : ''}`} />
                  </button>
                ) : null}
              </div>

              {detailTab === 'affairs' ? (
                /* 已完成事务视图主舞台 */
                <div data-testid="affairs-view" className="flex min-h-0 flex-1 flex-col overflow-hidden">
                  {/* 指令引导速查展开面板 */}
                  {cliGuideOpen ? (
                    <div
                      data-testid="cli-guide-panel"
                      className="shrink-0 border-b border-border-color bg-bg-secondary p-3.5 text-[12px] text-text-secondary"
                    >
                      <div className="flex flex-col gap-2.5">
                        <div className="flex items-center justify-between">
                          <span className="font-medium text-text-primary">
                            💡 {t('workbench.timeline.promptCommandLabel')}
                          </span>
                          <button
                            type="button"
                            onClick={() => void handleCopyText(t('workbench.timeline.promptCommand'))}
                            className="inline-flex items-center gap-1 rounded border border-accent-primary-border bg-accent-primary-10 px-2 py-0.5 text-[12px] font-medium text-accent-primary hover:bg-accent-primary-20"
                          >
                            <Copy size={11} />
                            <span>{t('workbench.timeline.copySummary')}</span>
                          </button>
                        </div>
                        <div className="rounded-[6px] border border-border-color bg-bg-primary px-3 py-1.5 font-mono text-[12px] text-accent-primary select-all">
                          {t('workbench.timeline.promptCommand')}
                        </div>

                        <div className="mt-1 flex flex-col gap-1.5">
                          <div className="flex items-center justify-between text-[11px] text-text-muted">
                            <span>{t('workbench.timeline.cliAddLabel')}</span>
                            <button
                              type="button"
                              onClick={() => void handleCopyText(affairsData?.cli_guide?.add_example || 'frago calendar add --title "..."')}
                              className="text-text-muted hover:text-text-primary"
                            >
                              <Copy size={11} />
                            </button>
                          </div>
                          <div className="rounded-[4px] bg-bg-primary px-2.5 py-1 font-mono text-[11px] text-text-secondary select-all truncate">
                            {affairsData?.cli_guide?.add_example || 'frago calendar add --title "完成核心功能" --summary "业务结论"'}
                          </div>
                        </div>
                      </div>
                    </div>
                  ) : null}

                  {/* 事务筛选工具栏 */}
                  <div className="flex min-h-[40px] shrink-0 flex-wrap items-center gap-2 border-b border-border-color bg-bg-secondary px-3.5 py-1.5 text-[12px]">
                    <div className="flex min-w-[200px] flex-1 items-center gap-1.5 rounded-[6px] border border-border-color bg-bg-card px-2 py-1 text-text-primary focus-within:border-border-strong">
                      <Search size={13} className="shrink-0 text-text-muted" />
                      <input
                        type="text"
                        data-testid="affair-search-input"
                        value={affairQuery}
                        onChange={(e) => setAffairQuery(e.target.value)}
                        placeholder={t('workbench.timeline.searchPlaceholder')}
                        className="w-full bg-transparent text-[12px] text-text-primary placeholder:text-text-muted focus:outline-none"
                      />
                      {affairQuery ? (
                        <button
                          type="button"
                          onClick={() => setAffairQuery('')}
                          className="text-text-muted hover:text-text-primary"
                        >
                          <X size={12} />
                        </button>
                      ) : null}
                    </div>

                    {/* 员工下拉筛选 */}
                    <div className="flex items-center gap-1">
                      <User size={12} className="text-text-muted" />
                      <select
                        data-testid="affair-employee-filter"
                        value={employeeFilter}
                        onChange={(e) => setEmployeeFilter(e.target.value)}
                        className="h-7 rounded-[6px] border border-border-color bg-bg-card px-2 text-[12px] text-text-secondary focus:outline-none"
                      >
                        <option value="all">{t('workbench.timeline.allEmployees')}</option>
                        {affairsData?.summary.employees.map((emp) => (
                          <option key={emp} value={emp}>
                            {emp}
                          </option>
                        ))}
                      </select>
                    </div>

                    {/* 分类下拉筛选 */}
                    <div className="flex items-center gap-1">
                      <Filter size={12} className="text-text-muted" />
                      <select
                        data-testid="affair-category-filter"
                        value={categoryFilter}
                        onChange={(e) => setCategoryFilter(e.target.value)}
                        className="h-7 rounded-[6px] border border-border-color bg-bg-card px-2 text-[12px] text-text-secondary focus:outline-none"
                      >
                        <option value="all">{t('workbench.timeline.allCategories')}</option>
                        {affairsData?.summary.categories.map((cat) => (
                          <option key={cat} value={cat}>
                            {cat}
                          </option>
                        ))}
                      </select>
                    </div>

                    <span className="font-mono text-[11px] text-text-muted">
                      {filteredAffairs.length} / {currentDayAffairs.length}
                    </span>
                  </div>

                  {/* 每日事务扁平分带台账（去盒中盒，单层外框 + 发丝线分带 + 左侧引线结论） */}
                  <div
                    data-testid="affairs-card-list"
                    className="min-h-0 flex-1 overflow-x-hidden overflow-y-auto px-4 pt-4 pb-10"
                  >
                    {filteredAffairs.length > 0 ? (
                      <div className="tl-affair-ledger shrink-0">
                        {filteredAffairs.map((affair) => (
                          <div
                            key={affair.id}
                            data-testid="affair-card"
                            className="tl-affair-row group relative"
                          >
                            {/* 顶栏：紧凑行内元数据与标题 + 悬停操作 */}
                            <div className="flex items-start justify-between gap-3">
                              <div className="flex min-w-0 flex-1 flex-col gap-1">
                                <div className="flex flex-wrap items-center gap-x-2 gap-y-0.5 text-[11px] text-text-muted">
                                  {affair.category ? (
                                    <span className="rounded-[4px] bg-bg-subtle px-1.5 py-[1px] font-medium text-text-secondary">
                                      {affair.category}
                                    </span>
                                  ) : null}
                                  {affair.employee ? (
                                    <span className="inline-flex items-center gap-1 font-mono text-text-secondary">
                                      <User size={10} />
                                      <span>@{affair.employee}</span>
                                    </span>
                                  ) : null}
                                  {affair.completed_at ? (
                                    <span className="font-mono tabular-nums text-text-dim">
                                      {affair.completed_at.slice(-8)}
                                    </span>
                                  ) : null}
                                </div>
                                <h3 className="font-sans text-[13.5px] font-semibold leading-snug text-text-primary">
                                  {affair.title}
                                </h3>
                              </div>

                              <div className="flex shrink-0 items-center gap-1 opacity-0 transition-opacity group-hover:opacity-100 focus-within:opacity-100">
                                {affair.summary ? (
                                  <button
                                    type="button"
                                    onClick={() => void handleCopyText(affair.summary)}
                                    title={t('workbench.timeline.copySummary')}
                                    className="flex h-6 w-6 items-center justify-center rounded text-text-muted transition-colors hover:bg-bg-active hover:text-text-primary"
                                  >
                                    <Copy size={12} />
                                  </button>
                                ) : null}
                                <button
                                  type="button"
                                  onClick={() => void handleDeleteAffair(affair.id, affair.date)}
                                  title={t('workbench.timeline.deleteAffair')}
                                  className="flex h-6 w-6 items-center justify-center rounded text-text-muted transition-colors hover:bg-bg-active hover:text-accent-error"
                                >
                                  <Trash2 size={12} />
                                </button>
                              </div>
                            </div>

                            {/* 业务结论：无内框、左侧发丝竖线引导 */}
                            {affair.summary ? (
                              <div className="tl-affair-summary">{affair.summary}</div>
                            ) : null}

                            {/* 关联会话、归档路径与标签：去边框紧凑索引条 */}
                            {(affair.sessions?.length || affair.artifacts?.length || affair.tags?.length) ? (
                              <div className="flex flex-wrap items-center gap-x-3 gap-y-1.5 pt-0.5 text-[11.5px]">
                                {affair.sessions && affair.sessions.length > 0 ? (
                                  <div className="flex flex-wrap items-center gap-1.5">
                                    <span className="text-[11px] text-text-dim">
                                      {t('workbench.timeline.sessionsLabel')}
                                    </span>
                                    {affair.sessions.map((sid) => (
                                      <button
                                        key={sid}
                                        type="button"
                                        onClick={() => onSelect(sid)}
                                        title={t('workbench.timeline.jumpToSession') + `: ${sid}`}
                                        className="inline-flex items-center gap-1 rounded-[4px] bg-accent-primary-10 px-1.5 py-[1px] font-mono text-[11px] text-accent-primary transition-colors hover:bg-accent-primary-20"
                                      >
                                        <ExternalLink size={10} />
                                        <span>#{sid.slice(0, 8)}</span>
                                      </button>
                                    ))}
                                  </div>
                                ) : null}

                                {affair.artifacts && affair.artifacts.length > 0 ? (
                                  <div className="flex flex-wrap items-center gap-1.5">
                                    <span className="text-[11px] text-text-dim">
                                      {t('workbench.timeline.artifactsLabel')}
                                    </span>
                                    {affair.artifacts.map((art, idx) => (
                                      <button
                                        key={idx}
                                        type="button"
                                        onClick={() => void handleCopyText(art)}
                                        title={`复制路径: ${art}`}
                                        className="inline-flex items-center gap-1 rounded-[4px] bg-bg-subtle px-1.5 py-[1px] font-mono text-[11px] text-text-secondary transition-colors hover:bg-bg-active hover:text-text-primary"
                                      >
                                        <FileText size={10} />
                                        <span className="max-w-[240px] truncate">
                                          {art.split('/').slice(-2).join('/')}
                                        </span>
                                        <Copy size={9} className="opacity-50" />
                                      </button>
                                    ))}
                                  </div>
                                ) : null}

                                {affair.tags && affair.tags.length > 0 ? (
                                  <div className="flex flex-wrap items-center gap-1.5 text-[11px] text-text-dim">
                                    {affair.tags.map((tag) => (
                                      <span key={tag}>#{tag}</span>
                                    ))}
                                  </div>
                                ) : null}
                              </div>
                            ) : null}
                          </div>
                        ))}
                      </div>
                    ) : (
                      /* 空状态友好引导卡片 */
                      <div className="flex flex-col items-center justify-center gap-3 rounded-[12px] border border-dashed border-border-color p-8 text-center">
                        <div className="flex h-12 w-12 items-center justify-center rounded-full bg-bg-secondary text-text-muted">
                          <CalendarCheck size={24} strokeWidth={1.5} />
                        </div>
                        <div className="flex flex-col gap-1">
                          <h4 className="text-[14px] font-medium text-text-primary">
                            {t('workbench.timeline.emptyTitle')}
                          </h4>
                          <p className="max-w-[380px] text-[12px] text-text-muted">
                            {t('workbench.timeline.emptyDesc')}
                          </p>
                        </div>
                        <button
                          type="button"
                          onClick={() => void handleCopyText(t('workbench.timeline.promptCommand'))}
                          className="mt-1 inline-flex items-center gap-1.5 rounded-[6px] border border-accent-primary-border bg-accent-primary-10 px-3 py-1.5 text-[12px] font-medium text-accent-primary transition-colors hover:bg-accent-primary-20"
                        >
                          <Sparkles size={13} />
                          <span>{t('workbench.timeline.promptCommand')}</span>
                          <Copy size={11} className="ml-1 opacity-70" />
                        </button>
                      </div>
                    )}
                  </div>
                </div>
              ) : (
                /* 会话时间轴 · 用量视图 (保留原实现) */
                <>
                  {/* Timeline 工具条：时间跨度提示 + 档位切换 + 平移/缩放 */}
                  <div className="flex h-9 shrink-0 items-center gap-2 border-b border-border-color bg-bg-secondary px-3">
                <Clock size={13} strokeWidth={1.5} className="shrink-0 text-text-muted" />
                <span className="min-w-0 truncate whitespace-nowrap font-mono text-[12px] text-text-muted">
                  {stamp(winStart)} → {stamp(winEnd)} · {spanLabel}
                </span>
                {activeTags.length > 0 ? (
                  <span className="rounded bg-bg-active px-1.5 py-0.5 text-[11px] text-text-secondary">
                    {t('workbench.timeline.crossDateCount', { count: lanes.length })}
                  </span>
                ) : null}

                <span className="ml-auto flex shrink-0 items-center gap-1">
                  <span className="flex items-center gap-0.5 rounded-[7px] bg-bg-subtle p-0.5">
                    {SPAN_HOURS.map((h, i) => (
                      <button
                        key={h}
                        type="button"
                        data-testid={`timeline-span-${h}`}
                        aria-pressed={!fitAll && spanIndex === i}
                        onClick={() => chooseSpan(i)}
                        className={`h-[22px] rounded-[5px] px-2 text-[11px] transition-colors ${
                          !fitAll && spanIndex === i
                            ? 'bg-bg-card font-medium text-text-primary shadow-[var(--seg-on-shadow)]'
                            : 'text-text-muted hover:bg-bg-hover hover:text-text-secondary'
                        }`}
                      >
                        {t(SPAN_SHORT_KEYS[i])}
                      </button>
                    ))}
                    <button
                      type="button"
                      data-testid="timeline-span-all"
                      aria-pressed={fitAll}
                      onClick={fitEverything}
                      className={`h-[22px] rounded-[5px] px-2 text-[11px] transition-colors ${
                        fitAll
                          ? 'bg-bg-card font-medium text-text-primary shadow-[var(--seg-on-shadow)]'
                          : 'text-text-muted hover:bg-bg-hover hover:text-text-secondary'
                      }`}
                    >
                      {t('workbench.timeline.all')}
                    </button>
                  </span>
                  <HeaderButton
                    testId="timeline-earlier"
                    label={t('workbench.timeline.earlier')}
                    onClick={() => pan(-1)}
                  >
                    <ChevronLeft size={15} />
                  </HeaderButton>
                  <HeaderButton
                    testId="timeline-later"
                    label={t('workbench.timeline.later')}
                    onClick={() => pan(1)}
                  >
                    <ChevronRight size={15} />
                  </HeaderButton>
                  <HeaderButton
                    testId="timeline-zoom-out"
                    label={t('workbench.timeline.zoomOut')}
                    onClick={() => zoom(1)}
                  >
                    <Minus size={14} />
                  </HeaderButton>
                  <HeaderButton
                    testId="timeline-zoom-in"
                    label={t('workbench.timeline.zoomIn')}
                    onClick={() => zoom(-1)}
                  >
                    <Plus size={14} />
                  </HeaderButton>
                </span>
              </div>

              {/* 刻度栏独立占顶行，下方轨道视口 100% 归 Virtuoso，防止 Virtuoso 内联 position:relative + top-6 造成底部溢出 24px 被遮挡。 */}
              <div className="relative h-6 shrink-0 overflow-hidden border-b border-border-color bg-bg-primary font-mono text-[11px] text-text-dim">
                {ticks.map((k, i) => (
                  <span
                    key={i}
                    className={`absolute top-[5px] whitespace-nowrap ${
                      k.day ? 'text-text-secondary' : ''
                    }`}
                    style={
                      k.at < 0.025
                        ? { left: `${k.at * 100}%`, paddingLeft: 4 }
                        : k.at > 0.975
                          ? { left: `${k.at * 100}%`, transform: 'translateX(-100%)', paddingRight: 4 }
                          : { left: `${k.at * 100}%`, transform: 'translateX(-50%)' }
                    }
                  >
                    {k.label}
                  </span>
                ))}
              </div>

              <div className="relative min-h-0 flex-1 overflow-hidden">
                <div className="pointer-events-none absolute inset-0 z-0">
                  {ticks.map((k, i) => (
                    <i
                      key={i}
                      className={`absolute bottom-0 top-0 w-px ${
                        k.day ? 'bg-border-color' : 'bg-border-subtle'
                      }`}
                      style={{ left: `${k.at * 100}%` }}
                    />
                  ))}
                  {nowAt >= 0 && nowAt <= 1.0001 ? (
                    <i
                      data-testid="timeline-now"
                      className="absolute bottom-0 top-0 w-px bg-accent-primary opacity-75"
                      style={{ left: `calc(${nowAt * 100}% - 1px)` }}
                      title={t('workbench.timeline.now')}
                    />
                  ) : null}
                </div>

                {!shownLanes.length ? (
                  <div className="relative z-[1] flex h-full flex-col items-center justify-center gap-1 px-6 text-[12px] text-text-muted">
                    <Clock size={22} strokeWidth={1.5} />
                    <span>
                      {activeTags.length
                        ? t('workbench.timeline.emptyFiltered')
                        : t('workbench.timeline.empty')}
                    </span>
                    <span className="text-text-dim">
                      {activeTags.length
                        ? t('workbench.timeline.emptyFilteredHint')
                        : t('workbench.timeline.emptyHint')}
                    </span>
                  </div>
                ) : (
                  <Virtuoso
                    className={`h-full w-full ${
                      dragging ? 'cursor-grabbing select-none' : 'cursor-grab'
                    }`}
                    data={blocks}
                    defaultItemHeight={ROW_HEIGHT}
                    initialItemCount={Math.min(blocks.length, 20)}
                    components={timelineListComponents}
                    scrollerRef={(ref) => setScroller(ref as HTMLElement | null)}
                    computeItemKey={(index, b) =>
                      b ? `b-${index}-${b.heads[0]?.s.session_id ?? ''}` : `b-${index}`
                    }
                    itemContent={(_index, block) =>
                      block ? (
                        <BlockRows
                          block={block}
                          winStart={winStart}
                          span={span}
                          selectedId={selectedId}
                          isPicked={isGroupPicked}
                          forYou={forYou}
                          laneTitle={laneTitle}
                          onSelect={selectLane}
                          onToggleToday={toggleToday}
                        />
                      ) : null
                    }
                  />
                )}
              </div>

              {/* 下方时间滚动条：整条 = 最早那场到现在，滑块 = 眼下窗口这一段。 */}
              <div
                ref={trackRef}
                onMouseDown={onTrackDown}
                title={`${stamp(oldest)} → ${t('workbench.timeline.now')}`}
                className="relative h-3.5 shrink-0 cursor-pointer border-t border-border-color bg-bg-secondary"
              >
                <div
                  data-thumb
                  onMouseDown={onThumbDown}
                  className={`absolute bottom-[3px] top-[3px] min-w-6 cursor-grab rounded-[4px] ${
                    dragging ? 'bg-text-dim' : 'bg-border-strong hover:bg-text-dim'
                  }`}
                  style={{ left: `${thumbAt.l * 100}%`, width: `${thumbAt.w * 100}%` }}
                />
              </div>

              <div className="flex shrink-0 items-center gap-3 border-t border-border-color bg-bg-secondary px-3 py-1.5 text-[11px] text-text-muted">
                <span className="min-w-0 flex-1 truncate">{t('workbench.timeline.footnote')}</span>
                {forYouCount ? (
                  <span className="flex shrink-0 items-center gap-1">
                    <span aria-hidden className="h-1.5 w-1.5 rounded-full bg-accent-primary" />
                    {t('workbench.timeline.waitingOnYou', { count: forYouCount })}
                  </span>
                ) : null}
                {runningCount ? (
                  <span className="shrink-0">
                    {t('workbench.timeline.running', { count: runningCount })}
                  </span>
                ) : null}
                <span className="shrink-0">
                  {t('workbench.timeline.shown', { count: shownLanes.length })}
                </span>
              </div>
            </>
          )}
        </div>
      </div>
    )}
      </div>
    </div>
  );
}

/**
 * 一项在虚拟化列表里对应一条主会话或分支会话（worker 会话不在 Timeline 中展开）。
 * 不在虚拟列表项根节点设 margin，避免 Virtuoso 测量行高时漏算外边距。
 */
function BlockRows({
  block,
  winStart,
  span,
  selectedId,
  isPicked,
  forYou,
  laneTitle,
  onSelect,
  onToggleToday,
}: {
  block: Block;
  winStart: number;
  span: number;
  selectedId: string | null;
  isPicked: (id: string) => boolean;
  forYou?: ForYouState;
  laneTitle: (x: Lane, hidden: number) => string;
  onSelect: (id: string) => void;
  onToggleToday: (id: string) => void;
}) {
  const hasKids = Boolean(block.kids && block.kids.length);
  return (
    <div
      className={
        hasKids ? 'rounded-[8px] shadow-[inset_0_0_0_1px_var(--border-color)]' : ''
      }
    >
      {block.heads.map((x) => (
        <LaneRow
          key={x.s.session_id}
          x={x}
          kind={hasKids ? 'head' : ''}
          winStart={winStart}
          span={span}
          selected={x.s.session_id === selectedId}
          picked={isPicked(x.s.session_id)}
          waiting={Boolean(forYou?.infoOf(x.s.session_id))}
          title={laneTitle(x, block.hidden)}
          onSelect={onSelect}
          onToggleToday={onToggleToday}
        />
      ))}
      {(block.kids ?? []).map((x) => (
        <LaneRow
          key={x.s.session_id}
          x={x}
          kind="kid"
          winStart={winStart}
          span={span}
          selected={x.s.session_id === selectedId}
          picked={isPicked(x.s.session_id)}
          waiting={Boolean(forYou?.infoOf(x.s.session_id))}
          title={laneTitle(x, 0)}
          onSelect={onSelect}
          onToggleToday={onToggleToday}
        />
      ))}
    </div>
  );
}

/**
 * 一行：条 + 标题 + 悬停动作。**自己量自己**。
 * 条高 26px（行高 40px），文本 12.5px 与工作台字阶一致；装不下时标签无边框干净延展在条外，告别虚线拼盒。
 */
function LaneRow({
  x,
  kind,
  winStart,
  span,
  selected,
  picked,
  waiting,
  title,
  onSelect,
  onToggleToday,
}: {
  x: Lane;
  kind: 'head' | 'kid' | '';
  winStart: number;
  span: number;
  selected: boolean;
  picked: boolean;
  waiting: boolean;
  title: string;
  onSelect: (id: string) => void;
  onToggleToday: (id: string) => void;
}) {
  const rowRef = useRef<HTMLDivElement>(null);
  const { t } = useTranslation();

  useLayoutEffect(() => {
    const row = rowRef.current;
    if (!row) return;
    const bar = row.querySelector<HTMLElement>('[data-bar]');
    const lb = row.querySelector<HTMLElement>('[data-label]');
    if (!bar || !lb) return;
    const width = row.clientWidth;
    if (!width) return;

    const L = ((x.start - winStart) / span) * width;
    const R = ((x.last - winStart) / span) * width;
    lb.style.maxWidth = '';
    const need = Math.min(lb.scrollWidth + 2, MAX_LABEL_PX);

    let beg = Math.max(0, L);
    let endPx = Math.min(width, R);
    const short = endPx - beg < MIN_BAR_PX;
    if (short) {
      endPx = Math.min(width, beg + MIN_BAR_PX);
      beg = endPx - MIN_BAR_PX;
    }

    const inside = endPx - beg - 4;
    const right = width - endPx - PAD;
    const left = beg - PAD;
    const spot: 'in' | 'r' | 'l' =
      inside >= need
        ? 'in'
        : right >= need
          ? 'r'
          : left >= need
            ? 'l'
            : inside >= right && inside >= left
              ? 'in'
              : right >= left
                ? 'r'
                : 'l';
    const at = spot === 'in' ? beg + 2 : spot === 'r' ? endPx + 4 : Math.max(PAD, beg - 4 - need);
    const max =
      spot === 'in'
        ? inside
        : spot === 'r'
          ? width - endPx - PAD
          : Math.max(0, beg - 4 - PAD);

    bar.style.left = `${short ? beg : L}px`;
    bar.style.width = `${short ? MIN_BAR_PX : Math.max(1, R - L)}px`;
    bar.style.borderRadius = '6px';

    lb.style.left = `${at}px`;
    lb.style.maxWidth = `${Math.min(MAX_LABEL_PX, Math.max(0, max))}px`;
    lb.style.border = 'none';
    if (spot === 'in') {
      lb.style.color = 'var(--text-primary)';
    } else {
      lb.style.color = 'var(--text-secondary)';
    }
  }, [span, winStart, x.last, x.start]);

  const duration = x.noReply ? t('workbench.timeline.noReply') : formatDuration(x.last - x.start);
  const isRunning = x.s.status === 'running';

  return (
    <div
      ref={rowRef}
      data-lane
      data-session-id={x.s.session_id}
      data-testid="timeline-lane"
      data-kind={kind || undefined}
      onClick={() => onSelect(x.s.session_id)}
      title={title}
      className={`group relative h-[40px] w-full cursor-pointer overflow-hidden transition-colors ${
        selected ? 'bg-bg-active' : 'hover:bg-bg-hover'
      }`}
    >
      <div
        data-bar
        className={`tl-lane-bar absolute top-[7px] h-[26px] ${
          kind === 'kid'
            ? 'is-kid'
            : x.noReply
              ? 'is-noreply'
              : isRunning
                ? 'is-running'
                : ''
        }`}
      />
      <div
        data-label
        className={`pointer-events-none absolute top-[7px] box-border flex h-[26px] items-center gap-1.5 overflow-hidden whitespace-nowrap px-2 text-[12.5px] leading-[22px] ${
          kind === 'kid' ? 'pl-4' : ''
        }`}
      >
        {waiting ? (
          <span
            aria-hidden
            title={t('workbench.forYou.label')}
            className="h-1.5 w-1.5 shrink-0 rounded-full bg-accent-primary"
          />
        ) : null}
        {picked ? <CalendarCheck size={13} className="shrink-0 text-text-muted" /> : null}
        <span className="min-w-0 overflow-hidden text-ellipsis text-[12.5px] font-medium">
          {stripTextQuoteBlocks(stripWebBridgeContext(x.s.title)) || x.s.title}
        </span>
        <span className="shrink-0 font-mono text-[11px] tabular-nums text-text-muted">{duration}</span>
      </div>
      {/* 悬停才出现：紧凑浮动「今天」胶囊，不遮盖大片内容 */}
      <button
        type="button"
        data-lane-action
        data-testid={`timeline-today-${x.s.session_id}`}
        title={picked ? t('workbench.timeline.removeToday') : t('workbench.timeline.addToday')}
        onClick={(e) => {
          e.stopPropagation();
          onToggleToday(x.s.session_id);
        }}
        className={`absolute right-2 top-[8px] z-[2] hidden h-[24px] items-center gap-1 rounded-[6px] border border-border-color bg-bg-elevated px-2 text-[11.5px] font-medium text-text-secondary shadow-sm group-hover:flex hover:text-text-primary ${
          picked ? 'text-accent-primary' : ''
        }`}
      >
        {picked ? <CalendarCheck size={12} /> : <CalendarPlus size={12} />}
        <span>{t('workbench.timeline.todayShort')}</span>
      </button>
    </div>
  );
}

function HeaderButton({
  testId,
  label,
  onClick,
  children,
}: {
  testId: string;
  label: string;
  onClick: () => void;
  children: ReactNode;
}) {
  return (
    <button
      type="button"
      data-testid={testId}
      onClick={onClick}
      title={label}
      aria-label={label}
      className="flex h-7 w-7 items-center justify-center rounded-[6px] text-text-secondary transition-colors hover:bg-bg-hover hover:text-text-primary"
    >
      {children}
    </button>
  );
}
