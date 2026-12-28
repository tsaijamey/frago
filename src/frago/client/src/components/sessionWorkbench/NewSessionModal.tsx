/**
 * NewSessionModal — 从浏览器起一场会话，并且**由人来挑用哪个客户端**。
 *
 * 建出来的是一场**普通会话**，不是什么网页专用的东西：它跟着各家自己的规矩起，记录写到
 * 各家自己该去的地方，下一次扫描它就是左栏里一行普通会话——同一个详情面板、同一条发送
 * 路径、同一份数据。
 *
 * ## 对话框在问三件事，标题就得是这三句问话
 *
 * 从前三块的标题是「用哪个客户端」「起始目录」「第一句话」——每一句都在说这一格**装的
 * 是什么**，没有一句在说**人该据此拿什么主意**。第一次打开的人于是要自己去猜：client 是
 * 谁？为什么非要挑个目录？下面那个框是必填的吗？三格并排、字重相同、没有分隔，看上去
 * 像三道无来由的填空题。
 *
 * 现在三块的标题是三句并列的问话——「交给哪个 agent 跑」「在哪个项目里干活」「想让它做
 * 什么」——各自跟一句灰字说清挑错了会怎样，块与块之间拿一道分隔线断开。人从上往下读一
 * 遍就知道自己在做什么决定，不必先理解 frago 的内部构造。
 *
 * ## 客户端怎么挑：为什么是一排可换行的按钮，而不是下拉框
 *
 * 从前这里只会起 claude。人本机装着 codex、装着 opencode，一个都挑不到——不是有意的
 * 取舍，是这条路上根本没有"挑一家"这个概念。
 *
 * 补的时候要先想清楚一件事：**将来这个数字会长。** 所以三个候选形态各自摆一摆：
 *
 * - 下拉框。省地方，但把"本机现在有几家可用"这件事藏进了一次点击。这恰恰是人第一次
 *   打开这个对话框最想知道的一句话。
 * - 一排单选按钮。看得见，但没装的那几家要么占着位置、要么整个消失；后者会让人以为
 *   frago 不支持它。
 * - **一排可换行的按钮，能挑的在前，用不了的折在一句话后面。** 选的是这个。可用的通常
 *   只有一两家，一眼看完；将来接到八家十家也只是多换一行，不会把对话框撑爆。用不了的
 *   一个不丢，点开就看得见"为什么用不了"——是没装，还是记录读不进工作台。
 *
 * 名单一个字都不写死在这里，来自 `/api/workbench/agents`（见 `useAgentClients`）。
 * 前端再抄一份的话，接新家的人改完 driver 会发现界面上它根本不出现。
 *
 * ## 工作目录：最近用过的那几个之外还得有路
 *
 * 后端一直收这个参数，只是从前界面从没送过，于是浏览器起的会话全落在家目录。挑它正是
 * 这个对话框存在的另一半理由。
 *
 * 但从前能挑的只有"最近开过会话的那几个目录"，外加家目录。**第一次用 frago 的人那份清
 * 单是空的**，于是唯一的出路是照着记忆手打一整条绝对路径——打错一个字就落进一个空目
 * 录，而人当场看不出来。所以这里补了一条翻目录的路（`browseDirectories`）：一层一层点
 * 进去，停在哪一层就是选了哪一层，子目录多的时候还能打字筛。
 *
 * 翻目录与最近用过的是**同一块地方的两个面**，不是上下堆着的两份清单：对话框一共就这么
 * 高，两份都摊开会把第一句话那一块挤出屏幕。
 *
 * ## 第一句话可以带图，也可以不写
 *
 * 从前这里只收文字。人开一场会话十有八九是为了说"照着这张图改"，而那张图在这一步贴不
 * 进来——只能先随便打一句、等会话起来、再到中栏输入区补发一次，而第一句话恰恰是最需要
 * 它的那一句。三条路（粘贴、拖入、选文件）与中栏输入区共用同一份判据（`useAttachments`）
 * 和同一条展示条（`AttachmentStrip`）：同一个动作在两处得是同一个结果。
 *
 * 它一直都是可以留空的（有图就能建），但界面从来没说过这件事，看上去跟上面两格一样是
 * 必填。那句"可以留空"现在写在框底下。
 *
 * ## 创建之后：编号未必当场就有
 *
 * claude 接受由调用方指定编号，点完创建当场就知道这一场叫什么，直接跳进去。codex 与
 * opencode 的编号由它们自己分配，frago 要等会话起来后认领——那一段空窗如实说出来，
 * 由 `useSessionLaunch` 拿着把手去等（见 `waitForSession`）。假装编号已经有了，界面会
 * 跳进一场并不存在的会话，人看到一片空记录流，以为刚开的会话丢了。
 *
 * **这个对话框只管建，不管等。** 建出去之后它自己关掉，等待那一段由左栏的启动卡与中栏
 * 的启动面板接手——对话框继续挂在屏幕上会挡住新会话本身，而人此刻要看的正是它。
 */

import { useCallback, useEffect, useMemo, useRef, useState, type ClipboardEvent, type DragEvent } from 'react';
import { useTranslation } from 'react-i18next';
import {
  AlertCircle,
  Check,
  ChevronDown,
  ChevronLeft,
  ChevronRight,
  Clock,
  CornerLeftUp,
  Folder,
  FolderSearch,
  Home,
  Info,
  RefreshCw,
  RotateCcw,
  Search,
  SlidersHorizontal,
  Sparkles,
  SquareTerminal,
  X,
} from 'lucide-react';
import { browseDirectories, getSystemDirectories } from '../../api/client';
import { getRecentDirectories, addRecentDirectory } from '../../utils/recentDirectories';
import { readEmployeeMru, sortEmployeesByMru, touchEmployeeMru } from '../../utils/employeeMru';
import AttachmentStrip from '@/components/ui/AttachmentStrip';
import {
  useAttachments,
  type AttachedDoc,
  type AttachedImage,
} from '@/hooks/useAttachments';
import EmployeeAvatar from '@/components/employees/EmployeeAvatar';
import { modKey } from '@/hooks/usePlatform';
import { useDataStore } from '@/stores/dataStore';
import { usePageStore } from '@/stores/pageStore';
import {
  employeeInitials,
  employeeSummary,
  kernelLabel,
  resolveEmployeeColor,
} from '@/components/employees/employeeMeta';
import {
  fetchEmployee,
  useEmployeeList,
  type EmployeeDetail,
  type EmployeePost,
} from '@/hooks/useEmployees';
import { withTilde } from './filePaths';
import PromptComposerBox, { extractClipboardFiles } from './PromptComposerBox';
import type { DirectoryListing, EmployeeItem, SkillItem } from '@/types/api';
import {
  createSession,
  employeeFollowsMain,
  pickDefaultAgent,
  resolveEmployeeKernel,
  useAgentClients,
  agentReasonText,
  type PendingLaunch,
} from '@/hooks/useAgentClients';

const LAST_EMPLOYEE_KEY = 'frago-workbench-last-employee';
const DEFAULT_EMPLOYEE_CWD = '~/.frago';
/** 优先展示区最多直接露出的最近选用员工胶囊数（2 行 × 3 列）；其余收进可搜索下拉面板。 */
const MAX_QUICK_EMPLOYEES = 6;
/** 目录卡片内联展示的最近目录上限，更多目录走「翻目录挑」。 */
const MAX_INLINE_DIR_CHOICES = 6;
/** 0 <= t < 150ms 静默等高占位，避免快响应下闪现灰色骨架。 */
const SKELETON_ENTER_DELAY_MS = 150;
/** 骨架一旦露出最少展示 200ms 再切出，避免临界响应频闪。 */
const SKELETON_MIN_DISPLAY_MS = 200;
/** 骨架持续超过 4s 在顶行右侧附轻提示，告知仍在读取。 */
const SLOW_LOADING_HINT_MS = 4000;
/** 员工轻视图硬超时 8s，超时后降级为非阻断内联状态卡。 */
const EMPLOYEE_LOAD_TIMEOUT_MS = 8000;
/** 骨架 6 枚胶囊文本条宽度错落分布，与视觉规格一致。 */
const SKELETON_CAPSULE_WIDTHS = ['62%', '74%', '56%', '68%', '78%', '60%'] as const;

type RawEmployeePhase = 'pending' | 'ready-employees' | 'ready-empty' | 'error-timeout';
type EmployeePhase =
  | 'loading-silent'
  | 'loading-skeleton'
  | 'ready-employees'
  | 'ready-empty'
  | 'error-timeout';

function readLastEmployee(): string | null {
  try {
    return localStorage.getItem(LAST_EMPLOYEE_KEY);
  } catch {
    return null;
  }
}

function rememberLastEmployee(memberPostId: string): void {
  try {
    localStorage.setItem(LAST_EMPLOYEE_KEY, memberPostId);
  } catch {
    // 隐私模式或配额满了写不进就算了
  }
}

export interface NewSessionDraft {
  text: string;
  images: AttachedImage[];
  documents: AttachedDoc[];
  cwd?: string;
  agent?: string | null;
}

function areNewSessionDraftsEqual(
  a: NewSessionDraft | null | undefined,
  b: NewSessionDraft | null | undefined
): boolean {
  const normA = a ?? null;
  const normB = b ?? null;
  if (normA === normB) return true;
  if (!normA || !normB) return false;
  if (
    normA.text !== normB.text ||
    (normA.cwd ?? '') !== (normB.cwd ?? '') ||
    (normA.agent ?? null) !== (normB.agent ?? null)
  ) {
    return false;
  }
  if (normA.images.length !== normB.images.length) return false;
  for (let i = 0; i < normA.images.length; i += 1) {
    const ia = normA.images[i];
    const ib = normB.images[i];
    if (ia.id !== ib.id || ia.name !== ib.name || ia.dataUrl !== ib.dataUrl) return false;
  }
  if (normA.documents.length !== normB.documents.length) return false;
  for (let i = 0; i < normA.documents.length; i += 1) {
    const da = normA.documents[i];
    const db = normB.documents[i];
    if (
      da.id !== db.id ||
      da.name !== db.name ||
      da.size !== db.size ||
      da.dataUrl !== db.dataUrl
    ) {
      return false;
    }
  }
  return true;
}

interface NewSessionModalProps {
  isOpen: boolean;
  onClose: () => void;
  /**
   * 建出去了。第二个参数是人刚打的那第一句话——面板交接后就没别的地方存了，而接下来
   * 那十几秒的等待要靠它告诉人"你在等的是哪一句"。第三个参数携带完整草稿（含附件），
   * 供启动失败时原位保留与「编辑重发」无损还原。
   */
  onCreated: (launch: PendingLaunch, text: string, draft?: NewSessionDraft) => void;
  /**
   * 锁定员工精简模式（员工聚焦页右栏内联新建）：
   * 传入后跳过全量员工拉取，隐藏模式二选一与员工网格，顶部收拢为 44px 员工上下文身份条，
   * 且不改写全局 Tasks 页的 `LAST_EMPLOYEE_KEY` 记忆。
   */
  lockedEmployee?: EmployeePost | null;
  /** 锁定员工模式下顶栏「详情设置」回调。 */
  onOpenEmployeeDetail?: (post: EmployeePost) => void;
  /** 启动失败后点「编辑重发」回填的原始草稿与附件。 */
  initialDraft?: NewSessionDraft | null;
  /** OS 2.0 精简弹窗模式：顶栏编辑岗位/关闭与附件按钮去字纯图标，隐藏底层 session id 认领科普。 */
  compactInV2?: boolean;
}

interface DirChoice {
  path: string;
  hint?: string;
}

export default function NewSessionModal({
  isOpen,
  onClose,
  onCreated,
  lockedEmployee = null,
  onOpenEmployeeDetail,
  initialDraft = null,
  compactInV2 = false,
}: NewSessionModalProps) {
  const { t } = useTranslation();
  const isLocked = Boolean(lockedEmployee);
  const lockedEmployeeId = lockedEmployee?.member_post_id ?? null;
  const lockedEmployeeCwd = lockedEmployee?.cwd ?? '';
  const switchPage = usePageStore((s) => s.switchPage);
  const allSkills = useDataStore((s) => s.skills);
  const lockedEmployeeRef = useRef<EmployeePost | null>(lockedEmployee);
  lockedEmployeeRef.current = lockedEmployee;
  const allSkillsRef = useRef<SkillItem[]>(allSkills);
  allSkillsRef.current = allSkills;
  const prevInitRef = useRef<{
    wasOpen: boolean;
    lockedEmployeeId: string | null;
    initialDraft: NewSessionDraft | null;
  }>({
    wasOpen: false,
    lockedEmployeeId: null,
    initialDraft: null,
  });
  const prevLockedCwdRef = useRef<string>(lockedEmployeeCwd);
  const dirLoadSeqRef = useRef(0);
  const [choices, setChoices] = useState<DirChoice[]>([]);
  const [dir, setDir] = useState('');
  const [text, setText] = useState('');
  const [skills, setSkills] = useState<SkillItem[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [creating, setCreating] = useState(false);
  const [agent, setAgent] = useState<string | null>(null);
  const [kernelMenuOpen, setKernelMenuOpen] = useState(false);
  const [cwdDrawerOpen, setCwdDrawerOpen] = useState(false);
  const [browsing, setBrowsing] = useState(false);
  const [listing, setListing] = useState<DirectoryListing | null>(null);
  const [browseLoading, setBrowseLoading] = useState(false);
  const [filter, setFilter] = useState('');
  /**
   * 选中的员工岗位编号：
   * - `null`：尚未根据员工列表完成初始化；
   * - `''`：用户明确切到了「普通会话（不带员工）」；
   * - 非空字符串：选中的 `member_post_id`。
   */
  const [selectedEmployeeId, setSelectedEmployeeId] = useState<string | null>(null);
  const [empDetail, setEmpDetail] = useState<EmployeeDetail | null>(null);
  const [empDetailLoading, setEmpDetailLoading] = useState(false);
  const [empDetailError, setEmpDetailError] = useState<string | null>(null);
  const [ctxOpen, setCtxOpen] = useState(false);
  const [empPickerOpen, setEmpPickerOpen] = useState(false);
  const [empQuery, setEmpQuery] = useState('');
  const [mruMap, setMruMap] = useState<Record<string, number>>(() => readEmployeeMru());
  const [slotSnapshotIds, setSlotSnapshotIds] = useState<string[] | null>(null);
  const [skeletonShownAt, setSkeletonShownAt] = useState<number | null>(null);
  const [slowHintVisible, setSlowHintVisible] = useState(false);
  const [enterFromSkeleton, setEnterFromSkeleton] = useState(false);
  const [plainFallback, setPlainFallback] = useState(false);
  const [expectSkeletonC3, setExpectSkeletonC3] = useState<boolean>(
    () => readLastEmployee() !== ''
  );
  const kernelWrapRef = useRef<HTMLDivElement | null>(null);
  const empPickerRef = useRef<HTMLDivElement | null>(null);
  const empSearchRef = useRef<HTMLInputElement | null>(null);
  const detailCacheRef = useRef<Map<string, EmployeeDetail>>(new Map());
  const detailSeqRef = useRef(0);
  const userTouchedEmployeeRef = useRef(false);
  const userTouchedAgentRef = useRef(false);
  const userTouchedDirRef = useRef(false);
  const { images, documents, addFiles, removeImage, removeDocument, clear, restore, count } =
    useAttachments();
  /** 连点几层，回来的顺序未必是点下去的顺序。只认最后一次点的那一层。 */
  const browseSeq = useRef(0);

  const addSkill = useCallback((skill: SkillItem) => {
    setSkills((prev) => (prev.some((s) => s.name === skill.name) ? prev : [...prev, skill]));
  }, []);
  const removeSkill = useCallback((name: string) => {
    setSkills((prev) => prev.filter((s) => s.name !== name));
  }, []);

  // 锁定员工模式下跳过全量员工拉取，首屏即开即用
  const empState = useEmployeeList(isOpen && !isLocked, {
    view: 'picker',
    timeoutMs: EMPLOYEE_LOAD_TIMEOUT_MS,
  });

  const rawPhase = useMemo<RawEmployeePhase>(() => {
    if (empState.loaded && empState.error === null) {
      return empState.employees.length > 0 ? 'ready-employees' : 'ready-empty';
    }
    if (!empState.loading && (empState.error !== null || empState.timedOut)) {
      return 'error-timeout';
    }
    return 'pending';
  }, [
    empState.loaded,
    empState.error,
    empState.employees.length,
    empState.loading,
    empState.timedOut,
  ]);

  // 五态防闪现定时机：150ms 进入骨架 + 4000ms 慢提示 + 200ms 骨架最短展示退出防抖，卸载/关闭全量清理。
  useEffect(() => {
    if (!isOpen) return;

    if (rawPhase === 'pending') {
      if (skeletonShownAt === null) {
        const enterTimer = window.setTimeout(() => {
          setSkeletonShownAt(Date.now());
        }, SKELETON_ENTER_DELAY_MS);
        return () => window.clearTimeout(enterTimer);
      }
      const slowDelay = Math.max(0, SLOW_LOADING_HINT_MS - SKELETON_ENTER_DELAY_MS);
      const slowTimer = window.setTimeout(() => {
        setSlowHintVisible(true);
      }, slowDelay);
      return () => window.clearTimeout(slowTimer);
    }

    if (skeletonShownAt !== null) {
      const elapsed = Date.now() - skeletonShownAt;
      const remaining = Math.max(0, SKELETON_MIN_DISPLAY_MS - elapsed);
      if (remaining === 0) {
        setSkeletonShownAt(null);
        setSlowHintVisible(false);
        setEnterFromSkeleton(true);
        return;
      }
      const exitTimer = window.setTimeout(() => {
        setSkeletonShownAt(null);
        setSlowHintVisible(false);
        setEnterFromSkeleton(true);
      }, remaining);
      return () => window.clearTimeout(exitTimer);
    }
  }, [isOpen, rawPhase, skeletonShownAt]);

  const employeePhase: EmployeePhase =
    skeletonShownAt !== null
      ? 'loading-skeleton'
      : rawPhase === 'pending'
        ? 'loading-silent'
        : rawPhase;

  const employeePlaceholderMinHeightClass = expectSkeletonC3
    ? 'min-h-[616px] sm:min-h-[396px] md:min-h-[356px]'
    : 'min-h-[536px] sm:min-h-[316px] md:min-h-[276px]';

  const handleRetryEmployees = useCallback(() => {
    setPlainFallback(false);
    setSkeletonShownAt(null);
    setSlowHintVisible(false);
    setEnterFromSkeleton(false);
    empState.reload();
  }, [empState]);

  const handleFallbackPlain = useCallback(() => {
    setPlainFallback(true);
    userTouchedEmployeeRef.current = true;
    setSelectedEmployeeId('');
    window.setTimeout(() => {
      document.getElementById('new-session-input-box')?.focus();
    }, 0);
  }, []);
  const orderedEmployees = useMemo<EmployeePost[]>(
    () => sortEmployeesByMru(empState.employees, mruMap),
    [empState.employees, mruMap]
  );
  const selectedEmployee = useMemo<EmployeePost | null>(() => {
    if (lockedEmployee) return lockedEmployee;
    if (!selectedEmployeeId) return null;
    return orderedEmployees.find((e) => e.member_post_id === selectedEmployeeId) ?? null;
  }, [lockedEmployee, orderedEmployees, selectedEmployeeId]);

  /**
   * 优先展示区（最多 6 个最近选用员工）：
   * - 按服务端真实历史会话 `last_used_at` 与本地 `localStorage` MRU 联合排序；
   * - 直接点击当前网格内的胶囊时锁定本轮槽位顺序，避免按钮在指针下原地闪跳；
   * - 从 `All` 下拉框或 `@` 选中非前 6 的员工时，立即将其晋升至首位并持久保存，刷新不丢。
   */
  const quickEmployees = useMemo<EmployeePost[]>(() => {
    if (orderedEmployees.length <= MAX_QUICK_EMPLOYEES) return orderedEmployees;
    let head = orderedEmployees.slice(0, MAX_QUICK_EMPLOYEES);
    if (slotSnapshotIds && slotSnapshotIds.length > 0) {
      const byId = new Map(orderedEmployees.map((e) => [e.member_post_id, e]));
      const resolved = slotSnapshotIds
        .map((id) => byId.get(id))
        .filter((e): e is EmployeePost => Boolean(e));
      if (resolved.length >= Math.min(MAX_QUICK_EMPLOYEES, orderedEmployees.length)) {
        head = resolved.slice(0, MAX_QUICK_EMPLOYEES);
      }
    }
    if (!selectedEmployee) return head;
    if (head.some((e) => e.member_post_id === selectedEmployee.member_post_id)) return head;
    return [selectedEmployee, ...head.slice(0, MAX_QUICK_EMPLOYEES - 1)];
  }, [orderedEmployees, slotSnapshotIds, selectedEmployee]);

  /** 可搜索下拉面板里的过滤结果（按 MRU 排序，支持按名称、编号、职责描述、内核名筛选）。 */
  const filteredEmployees = useMemo<EmployeePost[]>(() => {
    const q = empQuery.trim().toLowerCase();
    if (!q) return orderedEmployees;
    return orderedEmployees.filter(
      (e) =>
        e.title.toLowerCase().includes(q) ||
        e.member_post_id.toLowerCase().includes(q) ||
        (e.description || '').toLowerCase().includes(q) ||
        (e.work_scope || '').toLowerCase().includes(q) ||
        (e.agent_kernel || '').toLowerCase().includes(q)
    );
  }, [orderedEmployees, empQuery]);

  const clients = useAgentClients(isOpen);
  const selectable = useMemo(() => clients.agents.filter((a) => a.selectable), [clients.agents]);

  /**
   * 这一趟该选中谁，**在渲染里当场算出来**，不等任何副作用补。
   *
   * 从前这件事交给一个 `useEffect`：清单到了之后再 `setAgent` 一次。于是清单先画出来、
   * 选中态后落上，中间有一帧每个按钮都是「未选中」。人眼看不出这一帧，但断言看得见——
   * 本机连跑 120 次有 7 次落在这一帧上，机器快慢不同就时红时绿，报出来的还是「退回默认
   * 没生效」这种指向别处的结论。算在渲染里，清单出现的那一刻选中态就已经成立。
   *
   * 优先级（P1 > P2 > P3，与后端本体那一份投影一致）：人自己点过的那个最优先
   * （只要它现在挑得了），其次是所选员工岗位专配固定的内核，最后是设置页的
   * 「默认主 Agent」。人点过的那个现在挑不了时（卸了 / 坏了）不声张地往下退，
   * 不弹任何报错。
   *
   * **未专配的员工（含全部历史员工）跟随默认主 Agent，不拿它自己的 `agent_kernel`
   * 顶掉。** 从前这里是「对齐所选员工的内核」，于是人好不容易在设置里设好主力 Agent，
   * 一打开弹窗就被自动选中的那位员工的历史字段带跑。
   */
  const effectiveAgent = useMemo(() => {
    if (agent && selectable.some((a) => a.agent_type === agent)) return agent;
    if (selectedEmployee) {
      const own = resolveEmployeeKernel(
        selectedEmployee,
        clients.mainDefault,
        clients.fallbackDefault
      );
      if (own && selectable.some((a) => a.agent_type === own)) return own;
    }
    return pickDefaultAgent(clients.agents, clients.fallbackDefault, clients.mainDefault);
  }, [
    agent,
    selectable,
    clients.agents,
    clients.fallbackDefault,
    clients.mainDefault,
    selectedEmployee,
  ]);

  const chosen = useMemo(
    () => selectable.find((a) => a.agent_type === effectiveAgent) ?? null,
    [selectable, effectiveAgent]
  );

  /**
   * 这一趟的「默认那一家」是谁 —— 与 `effectiveAgent` 的区别是它**不采信人点过的那个**。
   *
   * 两个值放在一起才答得出「这次是不是临时切走了」：相等 = 默认态（界面保持清爽），
   * 不等 = 人手动点了别家（显示单行轻提示 + 「切回默认」）。
   */
  const defaultAgentType = useMemo(() => {
    if (selectedEmployee) {
      const own = resolveEmployeeKernel(
        selectedEmployee,
        clients.mainDefault,
        clients.fallbackDefault
      );
      if (own && clients.agents.some((a) => a.agent_type === own)) return own;
    }
    return pickDefaultAgent(clients.agents, clients.fallbackDefault, clients.mainDefault);
  }, [selectedEmployee, clients.agents, clients.fallbackDefault, clients.mainDefault]);

  const displayNameOf = useCallback(
    (agentType: string | null) =>
      clients.agents.find((a) => a.agent_type === agentType)?.display_name ?? agentType ?? '',
    [clients.agents]
  );

  const isTempSwitch = Boolean(
    effectiveAgent && defaultAgentType && effectiveAgent !== defaultAgentType
  );

  const applyEmployee = useCallback(
    (post: EmployeeItem | null, persist = false) => {
      if (persist) {
        userTouchedEmployeeRef.current = true;
      }
      setCtxOpen(false);
      setEmpDetail(null);
      setEmpDetailLoading(false);
      setEmpDetailError(null);
      setEmpPickerOpen(false);
      setEmpQuery('');
      if (!post) {
        setSelectedEmployeeId('');
        if (persist) rememberLastEmployee('');
        setSkills([]);
        if ((persist || !userTouchedDirRef.current) && choices.length > 0) {
          setDir(choices[0].path);
        }
        if (persist || !userTouchedAgentRef.current) {
          userTouchedAgentRef.current = false;
          setAgent(null);
        }
        return;
      }
      if (persist) {
        rememberLastEmployee(post.member_post_id);
        const currentQuickIds = quickEmployees.map((e) => e.member_post_id);
        const wasInQuick = currentQuickIds.includes(post.member_post_id);
        const nextMru = touchEmployeeMru(post.member_post_id);
        if (wasInQuick) {
          setSlotSnapshotIds((prev) => prev ?? currentQuickIds);
        } else {
          setSlotSnapshotIds(null);
        }
        setMruMap(nextMru);
      }
      setSelectedEmployeeId(post.member_post_id);
      if (persist || !userTouchedDirRef.current) {
        setDir(post.cwd || DEFAULT_EMPLOYEE_CWD);
      }
      setSkills(
        (post.skills ?? []).map((name) => {
          const matched = allSkills.find((s) => s.name === name);
          return matched ?? { name, description: '', file_path: '' };
        })
      );
      if (persist || !userTouchedAgentRef.current) {
        // 保持 agent=null，使 effectiveAgent 始终随最新 SWR mainDefault 与员工绑定实时派生，
        // 避免旧缓存里的内核抢先写死覆盖服务端最新默认主 Agent。
        userTouchedAgentRef.current = false;
        setAgent(null);
      }
    },
    [allSkills, choices, quickEmployees]
  );

  const selectEmployeeMode = useCallback(() => {
    if (selectedEmployee) return;
    const saved = readLastEmployee();
    const target =
      (saved ? orderedEmployees.find((e) => e.member_post_id === saved) : null) ??
      orderedEmployees[0] ??
      null;
    if (target) applyEmployee(target, true);
  }, [selectedEmployee, orderedEmployees, applyEmployee]);

  useEffect(() => {
    if (!empPickerOpen) return;
    const tId = window.setTimeout(() => empSearchRef.current?.focus(), 0);
    const onDocMouseDown = (e: MouseEvent) => {
      if (empPickerRef.current && !empPickerRef.current.contains(e.target as Node)) {
        setEmpPickerOpen(false);
      }
    };
    const onDocKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        setEmpPickerOpen(false);
      }
    };
    document.addEventListener('mousedown', onDocMouseDown);
    document.addEventListener('keydown', onDocKeyDown);
    return () => {
      window.clearTimeout(tId);
      document.removeEventListener('mousedown', onDocMouseDown);
      document.removeEventListener('keydown', onDocKeyDown);
    };
  }, [empPickerOpen]);

  // 内核下拉菜单外点与 Esc 收起
  useEffect(() => {
    if (!kernelMenuOpen) return;
    const onDocMouseDown = (e: MouseEvent) => {
      if (kernelWrapRef.current && !kernelWrapRef.current.contains(e.target as Node)) {
        setKernelMenuOpen(false);
      }
    };
    const onDocKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape') setKernelMenuOpen(false);
    };
    document.addEventListener('mousedown', onDocMouseDown);
    document.addEventListener('keydown', onDocKeyDown);
    return () => {
      document.removeEventListener('mousedown', onDocMouseDown);
      document.removeEventListener('keydown', onDocKeyDown);
    };
  }, [kernelMenuOpen]);

  useEffect(() => {
    return () => {
      dirLoadSeqRef.current += 1;
    };
  }, []);

  // 严格按生命周期边界初始化：仅在弹窗从关到开、锁定员工身份切换、或显式传入新重试草稿时重置表单；
  // 后台 30 秒刷新产生新的 lockedEmployee 对象引用或 allSkills 数组刷新绝不覆写 L1 未提交用户输入。
  useEffect(() => {
    if (!isOpen) {
      dirLoadSeqRef.current += 1;
      prevInitRef.current = {
        wasOpen: false,
        lockedEmployeeId: null,
        initialDraft: null,
      };
      setSkeletonShownAt(null);
      setSlowHintVisible(false);
      setEnterFromSkeleton(false);
      setPlainFallback(false);
      return;
    }

    const prev = prevInitRef.current;
    const openedNow = !prev.wasOpen;
    const lockedChanged = prev.lockedEmployeeId !== lockedEmployeeId;
    const draftChanged = !areNewSessionDraftsEqual(prev.initialDraft, initialDraft);
    if (!openedNow && !lockedChanged && !draftChanged) {
      return;
    }
    prevInitRef.current = {
      wasOpen: true,
      lockedEmployeeId,
      initialDraft,
    };

    const currentLocked = lockedEmployeeRef.current;
    const currentAllSkills = allSkillsRef.current;
    prevLockedCwdRef.current = currentLocked?.cwd ?? '';

    setText(initialDraft?.text ?? '');
    setSkills(
      currentLocked
        ? (currentLocked.skills ?? []).map((name) => {
            const matched = currentAllSkills.find((s) => s.name === name);
            return matched ?? { name, description: '', file_path: '' };
          })
        : []
    );
    setError(null);
    setCreating(false);
    setKernelMenuOpen(false);
    setCwdDrawerOpen(false);
    setBrowsing(false);
    setListing(null);
    setFilter('');
    setSelectedEmployeeId(currentLocked ? currentLocked.member_post_id : null);
    setEmpDetail(null);
    setEmpDetailLoading(false);
    setEmpDetailError(null);
    setCtxOpen(false);
    setEmpPickerOpen(false);
    setEmpQuery('');
    setMruMap(readEmployeeMru());
    setSlotSnapshotIds(null);
    setSkeletonShownAt(null);
    setSlowHintVisible(false);
    setEnterFromSkeleton(false);
    setPlainFallback(false);
    setExpectSkeletonC3(readLastEmployee() !== '');
    detailCacheRef.current.clear();
    detailSeqRef.current += 1;
    userTouchedEmployeeRef.current = false;
    userTouchedAgentRef.current = Boolean(initialDraft?.agent);
    userTouchedDirRef.current = Boolean(initialDraft?.cwd);
    setAgent(initialDraft?.agent ?? null);
    if (initialDraft && (initialDraft.images.length > 0 || initialDraft.documents.length > 0)) {
      restore(initialDraft.images, initialDraft.documents);
    } else {
      clear();
    }
    if (initialDraft?.cwd) {
      setDir(initialDraft.cwd);
    } else if (currentLocked) {
      setDir(currentLocked.cwd || DEFAULT_EMPLOYEE_CWD);
    } else {
      setDir('');
    }

    const seq = ++dirLoadSeqRef.current;

    const load = async () => {
      const recent = getRecentDirectories().map((r) => ({ path: r.path, hint: 'recent' }));
      let system: DirChoice[] = [];

      try {
        const dirs = await getSystemDirectories();
        if (dirs.home) system.push({ path: dirs.home, hint: 'home' });
        if (dirs.cwd && dirs.cwd !== dirs.home) system.push({ path: dirs.cwd, hint: 'cwd' });
      } catch {
        // Directory service unreachable — recents alone still allow a pick,
        // and the free-text field always works.
        system = [];
      }

      const seen = new Set(recent.map((r) => r.path));
      const merged = [...recent, ...system.filter((s) => !seen.has(s.path))];

      if (seq !== dirLoadSeqRef.current) return;
      setChoices(merged);
      setDir((prevDir) => prevDir || merged[0]?.path || '');
    };

    void load();
  }, [isOpen, lockedEmployeeId, initialDraft, clear, restore]);

  // 细粒度无损同步 1：技能目录异步到位或推送后，仅原地补齐已有技能标签缺失的描述与路径，
  // 绝不覆盖用户手动增删的技能，也绝不触碰正文、附件、内核或目录。
  useEffect(() => {
    if (!isOpen || allSkills.length === 0) return;
    const byName = new Map(allSkills.map((s) => [s.name, s]));
    setSkills((prev) => {
      if (prev.length === 0) return prev;
      let changed = false;
      const next = prev.map((item) => {
        if (item.description && item.file_path) return item;
        const matched = byName.get(item.name);
        if (!matched) return item;
        const nextDesc = item.description || matched.description || '';
        const nextPath = item.file_path || matched.file_path || '';
        if (nextDesc === item.description && nextPath === item.file_path) return item;
        changed = true;
        return { ...item, description: nextDesc, file_path: nextPath };
      });
      return changed ? next : prev;
    });
  }, [isOpen, allSkills]);

  // 细粒度无损同步 2：锁定员工模式下，若用户在弹窗内点 Settings 改了该员工默认目录，
  // 仅当用户尚未手动修改目录且默认目录字符串真正变化时温和同步 dir，绝不清空草稿与附件。
  useEffect(() => {
    if (!isOpen || !lockedEmployeeId) {
      prevLockedCwdRef.current = lockedEmployeeCwd;
      return;
    }
    if (prevLockedCwdRef.current === lockedEmployeeCwd) return;
    prevLockedCwdRef.current = lockedEmployeeCwd;
    if (userTouchedDirRef.current || initialDraft?.cwd) return;
    setDir(lockedEmployeeCwd || DEFAULT_EMPLOYEE_CWD);
  }, [isOpen, lockedEmployeeId, lockedEmployeeCwd, initialDraft?.cwd]);

  /**
   * 员工列表加载完成后，默认选中上次挑过的员工（或第一位员工）。
   * - 若用户上次明确选了「普通会话」（`saved === ''`），则保持普通会话模式；
   * - C3 保护：若用户在列表加载/SWR 期间已经手选员工或模式，绝不覆盖；
   * - C2 安全回退：若当前选中的记忆员工已被删除，自动安全回退首位可用员工（0 员工回退普通会话），且不覆盖用户手改的目录/内核/草稿。
   */
  useEffect(() => {
    if (!isOpen || isLocked || !empState.loaded || empState.error !== null) return;

    if (selectedEmployeeId === null) {
      if (userTouchedEmployeeRef.current || !orderedEmployees.length) return;
      const saved = readLastEmployee();
      if (saved === '') {
        setSelectedEmployeeId('');
        return;
      }
      const target =
        (saved ? orderedEmployees.find((e) => e.member_post_id === saved) : null) ??
        orderedEmployees[0];
      if (target) {
        applyEmployee(target, false);
      }
      return;
    }

    // C2 后台 SWR 同步后检测已删员工：仅当当前选中的员工不在最新列表中时做安全回退。
    if (selectedEmployeeId !== '') {
      const stillExists = orderedEmployees.some((e) => e.member_post_id === selectedEmployeeId);
      if (!stillExists) {
        const fallback = orderedEmployees[0] ?? null;
        if (fallback) {
          rememberLastEmployee(fallback.member_post_id);
          applyEmployee(fallback, false);
        } else {
          rememberLastEmployee('');
          setSelectedEmployeeId('');
          setSkills([]);
          setCtxOpen(false);
          setEmpDetail(null);
          setEmpDetailLoading(false);
          setEmpDetailError(null);
        }
      }
    }
  }, [isOpen, isLocked, empState.loaded, empState.error, selectedEmployeeId, orderedEmployees, applyEmployee]);

  /**
   * C5 按需详情加载：
   * - 默认折叠态（`ctxOpen === false`）发 0 次 `GET /api/employees/{id}` 请求；
   * - 仅在用户主动展开业务语境预览时按需拉取 `?include_available=false`（复用弹窗内缓存 + AbortController + 单调序号防竞态）。
   */
  const selectedEmployeeIdForDetail = selectedEmployee?.member_post_id ?? null;
  useEffect(() => {
    if (!isOpen || !selectedEmployeeIdForDetail) {
      setEmpDetail(null);
      setEmpDetailLoading(false);
      setEmpDetailError(null);
      return;
    }
    const memberPostId = selectedEmployeeIdForDetail;
    const cached = detailCacheRef.current.get(memberPostId) ?? null;
    if (!ctxOpen) {
      setEmpDetail(cached);
      setEmpDetailLoading(false);
      setEmpDetailError(null);
      return;
    }
    if (cached) {
      setEmpDetail(cached);
      setEmpDetailLoading(false);
      setEmpDetailError(null);
      return;
    }
    const seq = ++detailSeqRef.current;
    const controller = new AbortController();
    setEmpDetailLoading(true);
    setEmpDetailError(null);
    fetchEmployee(memberPostId, { includeAvailable: false, signal: controller.signal })
      .then((d) => {
        if (seq !== detailSeqRef.current) return;
        detailCacheRef.current.set(memberPostId, d);
        setEmpDetail(d);
        setEmpDetailError(null);
        setEmpDetailLoading(false);
      })
      .catch((e: unknown) => {
        if (seq !== detailSeqRef.current || controller.signal.aborted) return;
        setEmpDetailError(
          e instanceof Error ? e.message : t('employees.errors.detailFailedPlain')
        );
        setEmpDetailLoading(false);
      });
    return () => {
      controller.abort();
    };
  }, [isOpen, ctxOpen, selectedEmployeeIdForDetail, t]);

  /**
   * 清单一到就把默认那一家选上这件事，已经并进上面那个 `effectiveAgent` 的渲染期计算里，
   * 这里不再补一次 `setAgent`。
   *
   * 留着这个副作用不只是多余，还会把员工内核对齐那一支压掉：它会在清单刚到时就先把
   * 服务端建议的默认值写进 `agent`，而 `effectiveAgent` 见 `agent` 有值就直接采信，
   * 于是随后选中的员工配的是哪个内核就再也轮不上了。
   */

  /**
   * 翻进某一层。**停在哪一层就是选了哪一层**——翻到了想要的目录还得再点一次"就用这个"，
   * 是白白多出来的一步，而且那一步没做的人会以为自己已经选好了。
   */
  const openFolder = async (path: string) => {
    const seq = ++browseSeq.current;
    setBrowseLoading(true);
    try {
      const next = await browseDirectories(path);
      if (seq !== browseSeq.current) return;
      setListing(next);
      setFilter('');
      setDir(next.path);
    } catch {
      // 读不动就停在原地：清单整个消失，人会以为这条路根本走不通。
      if (seq === browseSeq.current) setListing(null);
    } finally {
      if (seq === browseSeq.current) setBrowseLoading(false);
    }
  };

  const toggleBrowsing = () => {
    const next = !browsing;
    setBrowsing(next);
    if (next) void openFolder(dir.trim());
  };

  const visibleEntries = useMemo(() => {
    const entries = listing?.entries ?? [];
    const needle = filter.trim().toLowerCase();
    return needle ? entries.filter((e) => e.name.toLowerCase().includes(needle)) : entries;
  }, [listing, filter]);

  const defaultSkillCount = selectedEmployee?.skills?.length ?? 0;
  // 只有图或只挑了 skill、一个字没打也算数：与会话详情输入区（Composer）同一条判据，服务端那边也认这一档。
  const canSubmit =
    !creating &&
    !!chosen &&
    dir.trim().length > 0 &&
    (text.trim().length > 0 || count > 0 || skills.length > defaultSkillCount);

  const ctx = empDetail?.business_context_block ?? '';
  const slots = empDetail?.managed_data.data_slots ?? [];
  const hasRealContextCounts = empDetail !== null;
  const folderCount = slots.length || selectedEmployee?.data_summary?.slot_count || 0;
  const entryCount =
    slots.reduce((n, s) => n + s.total_count, 0) ||
    selectedEmployee?.data_summary?.entry_count ||
    0;

  const handleDrop = (e: DragEvent<HTMLDivElement>) => {
    const files = e.dataTransfer?.files;
    if (!files || files.length === 0) return;
    e.preventDefault();
    void addFiles(files);
  };

  const handleContainerPaste = (e: ClipboardEvent<HTMLDivElement>) => {
    if (e.defaultPrevented) return;
    const extracted = extractClipboardFiles(e.clipboardData);
    if (extracted.length === 0) return;
    e.preventDefault();
    void addFiles(e.clipboardData?.files?.length ? e.clipboardData.files : extracted);
  };

  const handleCreate = async () => {
    if (!canSubmit || !chosen) return;
    setError(null);
    setCreating(true);
    try {
      const first = text.trim();
      const launch = await createSession({
        agent: chosen.agent_type,
        cwd: dir.trim(),
        text: first,
        images: images.map((im) => im.dataUrl),
        documents: documents.map((d) => ({ name: d.name, data: d.dataUrl })),
        ...(skills.length ? { skills: skills.map((s) => s.name) } : {}),
        ...(selectedEmployee ? { employee: selectedEmployee.member_post_id } : {}),
      });
      // 这里**不记**这次挑的那一家。临时切换只管这一场：下次打开仍稳定默认设置页里
      // 的「默认主 Agent」。从前那一行 `rememberLastAgent` 会把一次临时选择永久写进
      // 浏览器，之后每一场新会话都忘了切回主力。
      if (!isLocked && empState.employees.length > 0) {
        rememberLastEmployee(selectedEmployee ? selectedEmployee.member_post_id : '');
      }
      if (selectedEmployee) {
        setMruMap(touchEmployeeMru(selectedEmployee.member_post_id));
      }
      addRecentDirectory(dir.trim());
      const enrichedLaunch: PendingLaunch = selectedEmployee
        ? {
            ...launch,
            employee_id: selectedEmployee.member_post_id,
            employee_title: selectedEmployee.title,
            employee_color: resolveEmployeeColor(
              selectedEmployee.color,
              selectedEmployee.member_post_id
            ),
          }
        : launch;
      const submittedDraft: NewSessionDraft = {
        text: first,
        images: [...images],
        documents: [...documents],
        cwd: dir.trim(),
        agent: chosen.agent_type,
      };
      onCreated(enrichedLaunch, first, submittedDraft);
      onClose();
    } catch (e) {
      // 建不起来就**留在起始页里**并把话原样摆出来。关掉再弹一句提示，人打的那段话
      // 就没了，还得从头再敲一遍。
      setError(e instanceof Error ? e.message : t('workbench.errors.createFailedPlain'));
      setCreating(false);
    }
  };

  const currentKernelDisplay =
    chosen?.display_name ??
    (effectiveAgent ? kernelLabel(effectiveAgent) : t('workbench.newSession.probing'));
  const displayCwd = withTilde(dir.trim() || selectedEmployee?.cwd || DEFAULT_EMPLOYEE_CWD);
  const isDefaultBlocked = Boolean(
    clients.mainDefault?.blocked && (!selectedEmployee || employeeFollowsMain(selectedEmployee))
  );

  if (!isOpen) return null;

  return (
    <div
      data-testid="new-session-inline"
      data-locked-employee={lockedEmployee ? lockedEmployee.member_post_id : undefined}
      className="flex h-full min-h-0 min-w-0 flex-1 flex-col bg-bg-primary"
      onDragOver={(e) => e.preventDefault()}
      onDrop={handleDrop}
      onPaste={handleContainerPaste}
    >
      {/* 顶部栏：锁定员工模式为一行 44px 员工上下文身份条；全局 Tasks 模式保持 52px 页头 */}
      {lockedEmployee ? (
        <header className="empf-new-hd" data-testid="emp-focus-new-header">
          <div className="empf-new-hd-l">
            <EmployeeAvatar
              employeeId={lockedEmployee.member_post_id}
              avatar={lockedEmployee.avatar_resolved}
              size={24}
              testId="emp-focus-new-avatar"
              ariaLabel={lockedEmployee.title}
            />
            <h1 className="empf-new-hd-ttl">
              {t('workbench.newSession.titleWithEmployee', { name: lockedEmployee.title })}
            </h1>
          </div>
          <div className="empf-new-hd-r">
            {onOpenEmployeeDetail ? (
              <button
                type="button"
                className={compactInV2 ? 'emp-launch-settings is-icon-only' : 'emp-launch-settings'}
                data-testid="emp-focus-new-detail-btn"
                title={t('employees.sessions.editPost')}
                aria-label={t('employees.sessions.editPost')}
                onClick={() => onOpenEmployeeDetail(lockedEmployee)}
              >
                <SlidersHorizontal size={14} strokeWidth={1.7} />
                {compactInV2 ? null : <span>{t('workbench.launch.detailSettings')}</span>}
              </button>
            ) : null}
            <button
              type="button"
              data-testid="emp-focus-new-cancel-btn"
              title={t('workbench.newSession.cancel')}
              aria-label={t('workbench.newSession.cancel')}
              onClick={onClose}
              className={
                compactInV2
                  ? 'inline-flex h-7 w-7 shrink-0 items-center justify-center rounded-[7px] text-text-secondary transition-colors hover:bg-bg-hover hover:text-text-primary'
                  : 'h-7 shrink-0 rounded-[7px] px-2.5 text-[12px] text-text-secondary transition-colors hover:bg-bg-hover hover:text-text-primary'
              }
            >
              {compactInV2 ? <X size={15} strokeWidth={1.8} /> : t('workbench.newSession.cancel')}
            </button>
          </div>
        </header>
      ) : (
        <header className="flex h-[52px] shrink-0 items-center gap-2.5 border-b border-border-color px-4">
          <button
            type="button"
            onClick={onClose}
            className="hidden shrink-0 text-text-muted hover:text-text-primary phone:block"
            aria-label={t('workbench.page.backToList')}
          >
            <ChevronLeft size={16} />
          </button>
          <div className="flex min-w-0 flex-1 flex-col justify-center">
            <h1 className="min-w-0 truncate text-[14px] font-semibold leading-[1.3] text-text-primary">
              {selectedEmployee
                ? t('workbench.newSession.titleWithEmployee', { name: selectedEmployee.title })
                : t('workbench.newSession.title')}
            </h1>
            <div className="flex min-h-[15px] min-w-0 items-center gap-1.5 text-[11px] leading-[1.4] text-text-muted">
              {selectedEmployee ? (
                <>
                  <span
                    data-emp-color={resolveEmployeeColor(
                      selectedEmployee.color,
                      selectedEmployee.member_post_id
                    )}
                    className="inline-flex shrink-0 items-center gap-1 font-medium text-[var(--emp-fg,var(--text-secondary))]"
                  >
                    <span
                      aria-hidden
                      className="h-1.5 w-1.5 shrink-0 rounded-full bg-[var(--emp-fg,var(--accent-primary))]"
                    />
                    <span>{selectedEmployee.title}</span>
                  </span>
                  {(chosen || dir.trim()) ? (
                    <span aria-hidden className="shrink-0 text-text-dim">·</span>
                  ) : null}
                </>
              ) : null}
              {chosen ? (
                <>
                  <span className="shrink-0 whitespace-nowrap text-text-secondary">
                    {chosen.display_name}
                  </span>
                  {dir.trim() ? <span aria-hidden className="shrink-0 text-text-dim">·</span> : null}
                </>
              ) : null}
              {dir.trim() ? (
                <span className="min-w-[56px] truncate font-mono" title={dir.trim()}>
                  {withTilde(dir.trim())}
                </span>
              ) : null}
            </div>
          </div>
          <button
            type="button"
            onClick={onClose}
            className="h-7 shrink-0 rounded-[7px] px-2.5 text-[12px] text-text-secondary transition-colors hover:bg-bg-hover hover:text-text-primary"
          >
            {t('workbench.newSession.cancel')}
          </button>
        </header>
      )}

      {/* 居中起始舞台：锁定员工模式省去员工选择区，首屏重心直接给到宽敞输入框 */}
      <div
        className={
          isLocked
            ? 'empf-new-wrap'
            : 'flex min-h-0 flex-1 flex-col items-center overflow-y-auto px-8 pb-[clamp(24px,5vh,48px)] pt-[clamp(24px,5vh,64px)]'
        }
      >
        <div className={isLocked ? 'empf-new-stage' : 'flex w-full max-w-[720px] flex-col gap-5'}>
          {/* 1. 会话模式引导（仅全局 Tasks 模式呈现，锁定员工模式跳过） */}
          {isLocked ? null : employeePhase === 'loading-silent' ? (
            <div
              data-testid="new-session-employee-silent"
              aria-busy="true"
              className={`flex flex-col gap-3.5 px-0.5 ${employeePlaceholderMinHeightClass}`}
            />
          ) : employeePhase === 'loading-skeleton' ? (
            <div
              data-testid="new-session-employee-skeleton"
              role="status"
              aria-live="polite"
              aria-busy="true"
              className={`ns-emp-skeleton-fade flex flex-col gap-3.5 px-0.5 ${employeePlaceholderMinHeightClass}`}
            >
              <span className="sr-only">{t('workbench.newSession.employeeLoadingSr')}</span>

              {/* 层 A · 标题行 */}
              <div className="flex h-[20px] items-center justify-between gap-3">
                <div className="flex items-center gap-2.5">
                  <span className="ns-emp-skeleton-block h-[14px] w-[96px] rounded-[var(--radius-sm)] bg-bg-tertiary" />
                  <span className="ns-emp-skeleton-block hidden h-[11px] w-[210px] rounded-[var(--radius-sm)] bg-bg-hover sm:inline-block" />
                </div>
                {slowHintVisible ? (
                  <span
                    data-testid="new-session-employee-slow-hint"
                    className="shrink-0 text-[11px] text-text-muted"
                  >
                    {t('workbench.newSession.employeeLoadingSlowHint')}
                  </span>
                ) : (
                  <span className="ns-emp-skeleton-block h-[12px] w-[78px] rounded-[var(--radius-sm)] bg-bg-tertiary" />
                )}
              </div>

              {/* 层 B · 模式二选一双卡 */}
              <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                {[0, 1].map((idx) => (
                  <div
                    key={idx}
                    className="flex min-h-[88px] items-start gap-3 rounded-[var(--radius-lg)] border border-border-color bg-bg-secondary p-3.5"
                  >
                    <span className="ns-emp-skeleton-block mt-0.5 h-8 w-8 shrink-0 rounded-[var(--radius-md)] bg-bg-tertiary" />
                    <div className="flex min-w-0 flex-1 flex-col gap-2 pt-0.5">
                      <span className="ns-emp-skeleton-block h-[13px] w-[88px] rounded-[var(--radius-sm)] bg-bg-tertiary" />
                      <span className="ns-emp-skeleton-block h-[11px] w-[92%] rounded-[var(--radius-sm)] bg-bg-hover" />
                      <span className="ns-emp-skeleton-block h-[11px] w-[68%] rounded-[var(--radius-sm)] bg-bg-hover" />
                    </div>
                  </div>
                ))}
              </div>

              {/* 层 C · 专职员工容器 */}
              <div className="flex flex-col gap-3 rounded-[var(--radius-lg)] border border-border-color bg-bg-secondary p-3.5">
                {/* C1 · 子标题与全部按钮行 */}
                <div className="flex h-[28px] items-center justify-between gap-2">
                  <span className="ns-emp-skeleton-block h-[12px] w-[84px] rounded-[var(--radius-sm)] bg-bg-tertiary" />
                  <span className="ns-emp-skeleton-block h-[28px] w-[82px] rounded-[7px] bg-bg-tertiary" />
                </div>

                {/* C2 · 6 位员工胶囊网格 */}
                <div className="grid grid-cols-1 gap-2 sm:grid-cols-2 md:grid-cols-3">
                  {SKELETON_CAPSULE_WIDTHS.map((width, idx) => (
                    <div
                      key={idx}
                      className="flex h-8 items-center gap-2 rounded-[var(--radius-md)] border border-[var(--border-card,var(--border-subtle))] bg-bg-primary px-2.5"
                    >
                      <span className="ns-emp-skeleton-block h-[18px] w-[18px] shrink-0 rounded-[4px] bg-bg-tertiary" />
                      <span
                        className="ns-emp-skeleton-block h-[11px] rounded-[var(--radius-sm)] bg-bg-hover"
                        style={{ width }}
                      />
                    </div>
                  ))}
                </div>

                {/* C3 · 语境摘要折叠条（条件同步预判：仅当记忆不为普通会话 '' 时占位） */}
                {expectSkeletonC3 ? (
                  <div
                    data-testid="new-session-employee-skeleton-c3"
                    className="flex flex-col gap-2 border-t border-border-color pt-2.5"
                  >
                    <div className="flex h-[20px] items-center justify-between gap-2">
                      <span className="ns-emp-skeleton-block h-[14px] w-[72%] rounded-[var(--radius-sm)] bg-bg-hover" />
                      <span className="ns-emp-skeleton-block h-[18px] w-[48px] shrink-0 rounded-[4px] bg-bg-tertiary" />
                    </div>
                    <span className="ns-emp-skeleton-block h-[28px] w-full rounded-[7px] border border-[var(--border-card,var(--border-subtle))] bg-bg-primary" />
                  </div>
                ) : null}
              </div>
            </div>
          ) : employeePhase === 'error-timeout' ? (
            plainFallback ? (
              <div
                data-testid="new-session-employee-fallback-bar"
                className="flex items-center justify-between gap-2 rounded-[var(--radius-md)] border border-border-color bg-bg-secondary px-3 py-2 text-[12px] text-text-muted"
              >
                <span>{t('workbench.newSession.employeeFallbackBarHint')}</span>
                <button
                  type="button"
                  data-testid="new-session-employee-retry"
                  onClick={handleRetryEmployees}
                  className="inline-flex h-6 shrink-0 items-center gap-1 rounded-[6px] border border-border-strong bg-bg-primary px-2 text-[12px] font-medium text-text-primary transition-colors hover:bg-bg-hover"
                >
                  <RefreshCw size={12} className="shrink-0" />
                  <span>{t('workbench.newSession.employeeLoadRetry')}</span>
                </button>
              </div>
            ) : (
              <div
                data-testid="new-session-employee-error"
                role="alert"
                className={`flex flex-wrap items-start justify-between gap-3 rounded-[var(--radius-lg)] border p-3.5 ${
                  empState.timedOut
                    ? 'border-accent-warning-border bg-accent-warning-10'
                    : 'border-accent-error-border bg-accent-error-10'
                }`}
              >
                <div className="flex min-w-0 flex-1 items-start gap-2.5">
                  {empState.timedOut ? (
                    <Clock size={16} className="mt-0.5 shrink-0 text-accent-warning" />
                  ) : (
                    <AlertCircle size={16} className="mt-0.5 shrink-0 text-accent-error" />
                  )}
                  <div className="min-w-0 flex-1">
                    <p className="text-[13px] font-medium leading-[1.4] text-text-primary">
                      {empState.timedOut
                        ? t('workbench.newSession.employeeLoadTimeoutTitle')
                        : t('workbench.newSession.employeeLoadErrorTitle')}
                    </p>
                    <p className="mt-0.5 text-[12px] leading-[1.45] text-text-secondary">
                      {empState.timedOut
                        ? t('workbench.newSession.employeeLoadTimeoutDesc')
                        : t('workbench.newSession.employeeLoadErrorDesc')}
                    </p>
                  </div>
                </div>
                <div className="flex shrink-0 flex-wrap items-center gap-2">
                  <button
                    type="button"
                    data-testid="new-session-employee-retry"
                    onClick={handleRetryEmployees}
                    className="inline-flex h-7 items-center gap-1.5 rounded-[7px] border border-border-strong bg-bg-primary px-3 text-[12px] font-medium text-text-primary transition-colors hover:bg-bg-hover"
                  >
                    <RefreshCw size={13} className="shrink-0" />
                    <span>{t('workbench.newSession.employeeLoadRetry')}</span>
                  </button>
                  <button
                    type="button"
                    data-testid="new-session-employee-fallback-plain"
                    onClick={handleFallbackPlain}
                    className="inline-flex h-7 items-center rounded-[7px] px-2.5 text-[12px] text-text-secondary transition-colors hover:bg-bg-hover hover:text-text-primary"
                  >
                    {t('workbench.newSession.employeeFallbackPlain')}
                  </button>
                </div>
              </div>
            )
          ) : employeePhase === 'ready-employees' ? (
            <div
              className={`flex flex-col gap-3.5 px-0.5 ${enterFromSkeleton ? 'ns-emp-content-fade' : ''}`}
              data-testid="new-session-employee-section"
            >
              <div className="flex flex-wrap items-baseline justify-between gap-x-3 gap-y-1">
                <div className="flex flex-wrap items-baseline gap-x-2.5 gap-y-1">
                  <h2
                    id="new-session-employee"
                    className="text-[15px] font-semibold leading-[1.3] tracking-[-0.015em] text-text-primary"
                  >
                    {t('workbench.newSession.employeeLabel')}
                  </h2>
                </div>
                <button
                  type="button"
                  data-testid="manage-employees"
                  onClick={() => {
                    onClose();
                    switchPage('employees');
                  }}
                  className="shrink-0 text-[12px] font-medium text-text-secondary transition-colors hover:text-text-primary"
                >
                  {t('workbench.newSession.manageEmployees')} →
                </button>
              </div>

              {/* 顶层模式二选一卡片：一眼看懂「员工会话」与「普通会话」的区别 */}
              <div
                role="radiogroup"
                aria-labelledby="new-session-employee"
                className="grid grid-cols-1 gap-3 sm:grid-cols-2"
              >
                <button
                  type="button"
                  role="radio"
                  aria-checked={selectedEmployee !== null}
                  data-testid="new-session-mode-employee"
                  onClick={selectEmployeeMode}
                  className={`flex items-start gap-3 rounded-[12px] border p-3.5 text-left transition-[background-color,border-color,box-shadow] ${
                    selectedEmployee !== null
                      ? 'border-[var(--sel-border)] bg-[var(--sel-bg)] [box-shadow:var(--sel-shadow),inset_0_0_0_1px_var(--border-card)]'
                      : 'border-border-color bg-bg-secondary hover:border-border-strong hover:bg-bg-hover'
                  }`}
                >
                  <span
                    className={`mt-0.5 flex h-8 w-8 shrink-0 items-center justify-center rounded-[8px] border ${
                      selectedEmployee !== null
                        ? 'border-border-accent bg-accent-primary-10 text-accent-primary'
                        : 'border-border-color bg-bg-primary text-text-muted'
                    }`}
                  >
                    <Sparkles size={15} />
                  </span>
                  <div className="min-w-0 flex-1">
                    <div className="flex items-center gap-2">
                      <span className="text-[13px] font-semibold text-text-primary">
                        {t('workbench.newSession.employeeModeTitle')}
                      </span>
                      <span className="rounded-[5px] bg-accent-primary-10 px-1.5 py-0.5 text-[11px] font-medium text-accent-primary">
                        {t('workbench.newSession.employeeModeBadge')}
                      </span>
                    </div>
                    <p className="mt-1 text-[12px] leading-[1.45] text-text-muted">
                      {t('workbench.newSession.employeeModeDesc')}
                    </p>
                  </div>
                </button>

                <button
                  type="button"
                  role="radio"
                  aria-checked={selectedEmployee === null}
                  data-testid="new-session-employee-plain"
                  onClick={() => applyEmployee(null, true)}
                  title={t('workbench.newSession.plainSessionDesc')}
                  className={`flex items-start gap-3 rounded-[12px] border p-3.5 text-left transition-[background-color,border-color,box-shadow] ${
                    selectedEmployee === null
                      ? 'border-[var(--sel-border)] bg-[var(--sel-bg)] [box-shadow:var(--sel-shadow),inset_0_0_0_1px_var(--border-card)]'
                      : 'border-border-color bg-bg-secondary hover:border-border-strong hover:bg-bg-hover'
                  }`}
                >
                  <span
                    className={`mt-0.5 flex h-8 w-8 shrink-0 items-center justify-center rounded-[8px] border ${
                      selectedEmployee === null
                        ? 'border-border-strong bg-bg-primary text-text-primary'
                        : 'border-border-color bg-bg-primary text-text-muted'
                    }`}
                  >
                    <SquareTerminal size={15} strokeWidth={1.7} />
                  </span>
                  <div className="min-w-0 flex-1">
                    <div className="flex items-center gap-2">
                      <span className="text-[13px] font-semibold text-text-primary">
                        {t('workbench.newSession.plainSession')}
                      </span>
                    </div>
                    <p className="mt-1 text-[12px] leading-[1.45] text-text-muted">
                      {t('workbench.newSession.plainSessionDesc')}
                    </p>
                  </div>
                </button>
              </div>

              {/* 专职员工选择与语境摘要区：将员工胶囊与所选员工的业务语境合为一块宽松容器 */}
              <div
                data-emp-color={
                  selectedEmployee
                    ? resolveEmployeeColor(selectedEmployee.color, selectedEmployee.member_post_id)
                    : undefined
                }
                className={`flex flex-col gap-3 rounded-[12px] border p-3.5 transition-colors ${
                  selectedEmployee
                    ? 'border-[var(--emp-border,var(--border-color))] bg-bg-secondary'
                    : 'border-dashed border-border-color bg-bg-subtle'
                }`}
              >
                <div ref={empPickerRef} className="relative flex flex-col gap-2.5">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <span className="text-[12px] font-medium text-text-muted">
                      {selectedEmployee
                        ? t('workbench.newSession.employeeRosterLabel')
                        : t('workbench.newSession.employeeRosterPlainHint')}
                    </span>

                    {/* 可搜索的全部员工选择器（支持 100+ 员工瞬时过滤） */}
                    <button
                      type="button"
                      data-testid="employee-picker-trigger"
                      aria-expanded={empPickerOpen}
                      onClick={() => setEmpPickerOpen((v) => !v)}
                      className={`inline-flex h-7 shrink-0 items-center gap-1.5 rounded-[7px] border px-2.5 text-[12px] transition-colors ${
                        empPickerOpen
                          ? 'border-[var(--sel-border)] bg-[var(--sel-bg)] font-medium text-text-primary'
                          : 'border-border-color bg-bg-primary text-text-secondary hover:bg-bg-hover hover:text-text-primary'
                      }`}
                    >
                      <Search size={12} className="shrink-0 text-text-muted" />
                      <span>
                        {t('workbench.newSession.allEmployees', { n: empState.employees.length })}
                      </span>
                      <ChevronDown size={12} className="shrink-0 text-text-muted" />
                    </button>
                  </div>

                  {/* 优先展示区：最多 6 个最近选用员工（桌面端 2 行 × 3 列整齐网格，窄屏自适应） */}
                  <div
                    role="radiogroup"
                    aria-label={t('workbench.newSession.employeeRosterLabel')}
                    data-testid="new-session-quick-employees"
                    className="grid grid-cols-1 gap-2 sm:grid-cols-2 md:grid-cols-3"
                  >
                    {quickEmployees.map((post) => {
                      const selected = selectedEmployee?.member_post_id === post.member_post_id;
                      const empColor = resolveEmployeeColor(post.color, post.member_post_id);
                      return (
                        <button
                          key={post.member_post_id}
                          type="button"
                          role="radio"
                          aria-checked={selected}
                          data-testid={`new-session-employee-${post.member_post_id}`}
                          data-emp-color={empColor}
                          onClick={() => applyEmployee(post, true)}
                          title={employeeSummary(post) || post.title}
                          className={`inline-flex h-8 w-full min-w-0 items-center gap-2 rounded-[8px] border px-2.5 text-[13px] transition-colors ${
                            selected
                              ? 'border-[var(--emp-border,var(--sel-border))] bg-[color-mix(in_srgb,var(--emp-bg,var(--sel-bg))_52%,var(--bg-secondary))] font-semibold text-text-primary [box-shadow:inset_0_0_0_1px_var(--emp-border,var(--sel-border)),var(--sel-shadow)]'
                              : 'border-border-color bg-bg-primary text-text-secondary hover:border-border-strong hover:bg-bg-hover hover:text-text-primary'
                          }`}
                        >
                          <span
                            className="flex h-[18px] w-[18px] shrink-0 items-center justify-center rounded-[4px] border font-mono text-[11px] font-semibold"
                            style={{
                              background: 'var(--emp-bg, var(--bg-primary))',
                              color: 'var(--emp-fg, var(--text-primary))',
                              borderColor: 'var(--emp-border, var(--border-color))',
                            }}
                          >
                            {employeeInitials(post.member_post_id)}
                          </span>
                          <span className="min-w-0 flex-1 truncate text-left">{post.title}</span>
                        </button>
                      );
                    })}
                  </div>

                  {/* 可搜索下拉面板：最大高度 260px 滚动，100 个员工也不撑高页面 */}
                  {empPickerOpen ? (
                    <div
                      data-testid="employee-picker-popover"
                      className="absolute right-0 top-[34px] z-30 flex w-full max-w-[460px] flex-col overflow-hidden rounded-[10px] border border-border-strong bg-bg-secondary shadow-[0_12px_32px_rgba(0,0,0,0.38)]"
                    >
                      <div className="flex items-center gap-2 border-b border-border-color bg-bg-primary px-3 py-2">
                        <Search size={13} className="shrink-0 text-text-muted" />
                        <input
                          ref={empSearchRef}
                          type="text"
                          value={empQuery}
                          onChange={(e) => setEmpQuery(e.target.value)}
                          placeholder={t('workbench.newSession.searchEmployeesPlaceholder')}
                          data-testid="employee-picker-search"
                          className="min-w-0 flex-1 bg-transparent text-[13px] text-text-primary outline-none placeholder:text-text-muted"
                        />
                        {empQuery ? (
                          <button
                            type="button"
                            onClick={() => setEmpQuery('')}
                            className="rounded p-0.5 text-text-muted hover:text-text-primary"
                          >
                            <X size={12} />
                          </button>
                        ) : null}
                      </div>

                      <div className="flex max-h-[260px] flex-col divide-y divide-border-color overflow-y-auto">
                        {/* 下拉顶部固定「普通会话」入口 */}
                        <button
                          type="button"
                          onClick={() => applyEmployee(null, true)}
                          className={`flex items-center gap-2.5 px-3 py-2 text-left transition-colors ${
                            selectedEmployee === null
                              ? 'bg-[var(--sel-bg)] text-text-primary'
                              : 'hover:bg-bg-hover'
                          }`}
                        >
                          <span className="flex h-[24px] w-[24px] shrink-0 items-center justify-center rounded-[5px] border border-border-color bg-bg-primary text-text-secondary">
                            <SquareTerminal size={12} />
                          </span>
                          <div className="min-w-0 flex-1">
                            <div className="truncate text-[13px] font-medium text-text-primary">
                              {t('workbench.newSession.plainSession')}
                            </div>
                            <div className="truncate text-[11px] text-text-muted">
                              {t('workbench.newSession.plainSessionDesc')}
                            </div>
                          </div>
                        </button>

                        {filteredEmployees.length ? (
                          filteredEmployees.map((post) => {
                            const selected =
                              selectedEmployee?.member_post_id === post.member_post_id;
                            const empColor = resolveEmployeeColor(post.color, post.member_post_id);
                            const summary = employeeSummary(post);
                            return (
                              <button
                                key={post.member_post_id}
                                type="button"
                                data-testid={`picker-employee-${post.member_post_id}`}
                                data-emp-color={empColor}
                                onClick={() => applyEmployee(post, true)}
                                className={`flex items-center gap-2.5 px-3 py-2 text-left transition-colors ${
                                  selected
                                    ? 'bg-[var(--sel-bg)] text-text-primary'
                                    : 'hover:bg-bg-hover'
                                }`}
                              >
                                <span
                                  className="flex h-[24px] w-[24px] shrink-0 items-center justify-center rounded-[5px] border font-mono text-[10px] font-semibold"
                                  style={{
                                    background: 'var(--emp-bg, var(--bg-primary))',
                                    color: 'var(--emp-fg, var(--text-primary))',
                                    borderColor: 'var(--emp-border, var(--border-color))',
                                  }}
                                >
                                  {employeeInitials(post.member_post_id)}
                                </span>
                                <div className="min-w-0 flex-1">
                                  <div className="flex items-center justify-between gap-2">
                                    <span className="truncate text-[13px] font-semibold text-text-primary">
                                      {post.title}
                                    </span>
                                    <span className="shrink-0 rounded-[4px] border border-border-color bg-bg-primary px-1.5 font-mono text-[10px] text-text-secondary">
                                      {kernelLabel(post.agent_kernel)}
                                    </span>
                                  </div>
                                  {summary ? (
                                    <div className="truncate text-[11px] text-text-muted">
                                      {summary}
                                    </div>
                                  ) : null}
                                </div>
                              </button>
                            );
                          })
                        ) : (
                          <p className="px-3 py-4 text-center text-[12px] text-text-muted">
                            {t('workbench.newSession.noEmployeeMatch')}
                          </p>
                        )}
                      </div>
                    </div>
                  ) : null}
                </div>

                {/* 选中员工时的精简职责与业务语境预览栏 */}
                {selectedEmployee ? (
                  <div className="flex flex-col gap-2 border-t border-border-color pt-2.5">
                    <div className="flex items-center justify-between gap-2 text-[12px]">
                      <span className="min-w-0 flex-1 truncate text-text-secondary">
                        {employeeSummary(selectedEmployee)}
                      </span>
                      <span className="shrink-0 rounded-[4px] border border-border-color bg-bg-primary px-1.5 py-0.5 font-mono text-[10px] text-text-secondary">
                        {kernelLabel(selectedEmployee.agent_kernel)}
                      </span>
                    </div>

                    <button
                      type="button"
                      className="flex h-7 w-full min-w-0 items-center gap-2 rounded-[7px] bg-bg-primary px-2.5 text-left transition-colors hover:bg-bg-hover"
                      onClick={() => setCtxOpen((v) => !v)}
                      aria-expanded={ctxOpen}
                      data-testid="employee-context-toggle"
                    >
                      {ctxOpen ? (
                        <ChevronDown size={13} className="shrink-0 text-text-muted" />
                      ) : (
                        <ChevronRight size={13} className="shrink-0 text-text-muted" />
                      )}
                      <Sparkles size={13} className="shrink-0 text-text-muted" />
                      <span className="shrink-0 text-[12px] font-semibold text-text-primary">
                        {t('employees.launch.contextTitle')}
                      </span>
                      <span className="min-w-0 flex-1 truncate text-[12px] text-text-muted">
                        {empDetailError
                          ? t('employees.launch.contextFailed')
                          : hasRealContextCounts
                            ? t('employees.launch.contextSummary', {
                                folders: folderCount,
                                entries: entryCount,
                                domains: empDetail?.managed_data.knowledge_domains.length ?? 0,
                                recipes: empDetail?.managed_data.recipes.length ?? 0,
                              })
                            : empDetailLoading
                              ? t('employees.launch.contextLoading')
                              : null}
                      </span>
                      <span className="shrink-0 text-[12px] text-text-secondary">
                        {ctxOpen
                          ? t('employees.launch.contextHide')
                          : t('employees.launch.contextPreview')}
                      </span>
                    </button>

                    {ctxOpen ? (
                      <div className="rounded-[8px] border border-border-color bg-bg-primary px-3 py-2.5">
                        {ctx ? (
                          <pre className="max-h-56 min-w-0 max-w-full overflow-auto whitespace-pre-wrap break-words [overflow-wrap:anywhere] font-mono text-[11px] leading-[1.55] text-text-secondary">
                            {ctx}
                          </pre>
                        ) : empDetailLoading ? (
                          <div
                            data-testid="employee-context-skeleton"
                            role="status"
                            aria-live="polite"
                            aria-busy="true"
                            className="flex flex-col gap-2 py-0.5"
                          >
                            <span className="sr-only">{t('employees.launch.contextLoading')}</span>
                            <span className="ns-emp-skeleton-block h-[11px] w-[88%] rounded-[var(--radius-sm)] bg-bg-hover" />
                            <span className="ns-emp-skeleton-block h-[11px] w-[74%] rounded-[var(--radius-sm)] bg-bg-hover" />
                            <span className="ns-emp-skeleton-block h-[11px] w-[62%] rounded-[var(--radius-sm)] bg-bg-hover" />
                          </div>
                        ) : (
                          <p className="text-[12px] text-text-muted">
                            {empDetailError ?? t('employees.launch.contextLoading')}
                          </p>
                        )}
                      </div>
                    ) : null}
                  </div>
                ) : null}
              </div>
            </div>
          ) : null}

          {/* 2. 核心首条消息输入框卡片（复用统一的 PromptComposerBox，支持 `@` 挑员工、`/` 挑 skill、自动增高、粘贴/拖拽附件） */}
          <PromptComposerBox
            text={text}
            onChangeText={setText}
            skills={skills}
            onAddSkill={addSkill}
            onRemoveSkill={removeSkill}
            employees={isLocked ? [] : selectedEmployee ? [selectedEmployee] : []}
            employeesCatalog={isLocked ? [] : orderedEmployees}
            onAddEmployee={isLocked ? undefined : (emp) => applyEmployee(emp, true)}
            onRemoveEmployee={isLocked ? undefined : () => applyEmployee(null, true)}
            onAddFiles={addFiles}
            attachCount={count}
            canSubmit={canSubmit}
            submitting={creating}
            onSubmit={handleCreate}
            onCancel={isLocked ? onClose : undefined}
            autoFocus={isLocked}
            placeholder={
              lockedEmployee
                ? t('employees.launch.firstMessagePlaceholder', { name: lockedEmployee.title })
                : t('workbench.newSession.firstMessagePlaceholder')
            }
            idPrefix="new-session"
            textareaId="new-session-input-box"
            ariaLabelledBy={isLocked ? undefined : 'new-session-first'}
            minLines={4}
            maxLines={9}
            menuPlacement="below"
            className="shadow-[0_6px_24px_rgba(0,0,0,0.14)]"
            headerSlot={
              isLocked ? undefined : (
                <div className="mb-1 flex items-baseline justify-between gap-2">
                  <label
                    id="new-session-first"
                    htmlFor="new-session-input-box"
                    className="text-[13px] font-medium text-text-secondary"
                  >
                    {t('workbench.newSession.firstMessage')}
                  </label>
                  <span className="text-[12px] text-text-muted">
                    {t('workbench.newSession.firstMessageOptional')}
                  </span>
                </div>
              )
            }
            attachmentSlot={
              <AttachmentStrip
                images={images}
                documents={documents}
                onRemoveImage={removeImage}
                onRemoveDocument={removeDocument}
                idPrefix="new-session"
              />
            }
            attachButtonLabel={t('workbench.newSession.attach')}
            attachIconOnly={compactInV2}
            rightActionsSlot={
              <span className="mr-1 font-mono text-[11px] text-text-dim">{modKey}↵</span>
            }
            submitLabel={
              isLocked ? t('employees.launch.start') : t('workbench.newSession.create')
            }
          />

          {/* 3. 全站同构单行紧凑参数条：本次内核下拉 + 工作目录胶囊（按需展开抽屉） */}
          <div className="ns-unified-params" data-testid="ns-unified-params">
            {/* 本次内核紧凑下拉 */}
            <div className="emp-launch-kwrap" ref={kernelWrapRef}>
              <button
                type="button"
                className={`emp-launch-pill ${kernelMenuOpen ? 'on' : ''} ${
                  isDefaultBlocked && !isTempSwitch ? 'is-warn' : ''
                }`}
                data-testid="ns-kernel-trigger"
                aria-expanded={kernelMenuOpen}
                aria-haspopup="listbox"
                disabled={creating || (clients.loading && !clients.agents.length)}
                onClick={() => setKernelMenuOpen((v) => !v)}
              >
                <span className="kdot" />
                <span className="klbl">{currentKernelDisplay}</span>
                {isTempSwitch ? (
                  <span className="ktag" data-testid="new-session-temp-switch-badge">
                    {t('workbench.newSession.tempSwitchBadge')}
                  </span>
                ) : null}
                <ChevronDown size={12.5} strokeWidth={1.7} />
              </button>

              {kernelMenuOpen ? (
                <div
                  className="emp-launch-kmenu"
                  role="listbox"
                  aria-label={t('workbench.newSession.clientLabel')}
                  data-testid="ns-kernel-menu"
                >
                  <div className="emp-launch-kmenu-hd">{t('workbench.newSession.clientLabel')}</div>
                  {clients.agents.map((c) => {
                    const selected = c.agent_type === effectiveAgent;
                    return (
                      <button
                        key={c.agent_type}
                        type="button"
                        role="option"
                        aria-selected={selected}
                        disabled={!c.selectable}
                        data-testid={`agent-${c.agent_type}`}
                        title={c.path ?? undefined}
                        className={`emp-launch-kopt ${selected ? 'on' : ''}`}
                        onClick={() => {
                          userTouchedAgentRef.current = true;
                          setAgent(c.agent_type);
                          setKernelMenuOpen(false);
                        }}
                      >
                        <span className="kdot" />
                        <span className="kn">{c.display_name}</span>
                        {!c.selectable ? (
                          <span className="kmeta">{agentReasonText(c.reason)}</span>
                        ) : selected ? (
                          <Check
                            size={13}
                            strokeWidth={2.2}
                            style={{ color: 'var(--accent-primary)' }}
                          />
                        ) : null}
                      </button>
                    );
                  })}
                </div>
              ) : null}
            </div>

            {/* 工作目录紧凑路径胶囊（点击按需展开抽屉） */}
            <button
              type="button"
              className={`emp-launch-pill emp-launch-cwd-pill ${cwdDrawerOpen ? 'on' : ''}`}
              data-testid="ns-cwd-toggle"
              aria-expanded={cwdDrawerOpen}
              disabled={creating}
              title={dir.trim() || displayCwd}
              onClick={() => {
                setCwdDrawerOpen((v) => !v);
              }}
            >
              <Folder size={12.5} strokeWidth={1.7} />
              <span className="path">{displayCwd}</span>
              <ChevronDown size={12} strokeWidth={1.7} />
            </button>

            {isTempSwitch && defaultAgentType ? (
              <button
                type="button"
                className="emp-launch-restore"
                data-testid="new-session-revert-default"
                onClick={() => {
                  userTouchedAgentRef.current = false;
                  setAgent(null);
                }}
              >
                <RotateCcw size={11.5} strokeWidth={1.8} />
                <span>
                  {t('workbench.newSession.revertDefault')} ({displayNameOf(defaultAgentType)})
                </span>
              </button>
            ) : null}
          </div>

          {/* 默认内核异常或无可用内核时的极简出口提示 */}
          {isDefaultBlocked && clients.mainDefault ? (
            <div
              data-testid="new-session-default-unavailable"
              className="flex flex-wrap items-center gap-x-3 gap-y-1 rounded-[8px] border border-accent-warning-border bg-accent-warning-10 px-3 py-2 text-[12px] text-text-secondary"
            >
              <span>
                {t('workbench.newSession.defaultUnavailable', {
                  name: displayNameOf(clients.mainDefault.agent_kernel),
                  reason: agentReasonText(clients.mainDefault.block_reason),
                })}
              </span>
              <a
                href="#/settings?tab=general"
                className="font-medium text-accent-primary hover:underline"
                data-testid="new-session-goto-settings"
              >
                {t('workbench.newSession.gotoSettings')}
              </a>
            </div>
          ) : null}

          {clients.error ? (
            <p className="break-words text-xs text-accent-error">{clients.error}</p>
          ) : !clients.loading && !selectable.length ? (
            <p className="break-words text-xs text-accent-error">
              {t('workbench.newSession.noneAvailable')}
            </p>
          ) : null}

          {/* 编号需认领的内核给一句轻提示（OS 2.0 精简态隐藏内部 session id 科普） */}
          {!compactInV2 && chosen?.id_origin === 'claimed' ? (
            <p className="flex items-center gap-1.5 text-[11.5px] leading-[1.45] text-text-muted">
              <Info size={12.5} className="shrink-0 text-text-dim" />
              <span>{t('workbench.newSession.claimedHint', { name: chosen.display_name })}</span>
            </p>
          ) : null}

          {error && (
            <p className="break-words rounded-[8px] bg-accent-error-10 px-3 py-2 text-xs text-accent-error">
              {t('workbench.newSession.createFailed', { reason: error })}
            </p>
          )}

          {/* 按需展开的工作目录抽屉 */}
          {cwdDrawerOpen ? (
            <div className="emp-launch-cwd-drawer" data-testid="ns-cwd-drawer">
              <div className="flex flex-wrap items-center gap-2">
                <label
                  id="new-session-cwd"
                  htmlFor="new-session-cwd-path"
                  className="inline-flex shrink-0 items-center gap-1.5 text-[12px] font-medium text-text-secondary"
                  title={t('workbench.newSession.cwdHint')}
                >
                  <Folder size={14} className="text-text-muted" />
                  {t('workbench.newSession.cwdLabel')}
                </label>

                <input
                  id="new-session-cwd-path"
                  type="text"
                  value={dir}
                  onChange={(e) => {
                    userTouchedDirRef.current = true;
                    setDir(e.target.value);
                  }}
                  placeholder="/absolute/path"
                  aria-label={t('workbench.newSession.cwdPathLabel')}
                  className="h-7 min-w-[160px] flex-1 rounded-[7px] border border-border-color bg-bg-primary px-2.5 font-mono text-[12px] text-text-primary outline-none focus:border-[var(--sel-border)]"
                />

                <button
                  type="button"
                  data-testid="toggle-browse-dirs"
                  onClick={toggleBrowsing}
                  aria-expanded={browsing}
                  className={`inline-flex h-7 shrink-0 items-center gap-1.5 rounded-[7px] border px-2.5 text-[12px] transition-colors ${
                    browsing
                      ? 'border-[var(--sel-border)] bg-[var(--sel-bg)] text-text-primary'
                      : 'border-border-color bg-bg-primary text-text-secondary hover:bg-bg-hover hover:text-text-primary'
                  }`}
                >
                  <FolderSearch size={13} strokeWidth={1.5} />
                  {browsing
                    ? t('workbench.newSession.cwdBrowseClose')
                    : t('workbench.newSession.cwdBrowse')}
                </button>
              </div>

              {browsing ? (
                <div className="flex flex-col gap-2 border-t border-border-color pt-2.5">
                  <div className="flex items-center gap-2">
                    <button
                      type="button"
                      data-testid="browse-up"
                      disabled={!listing?.parent || browseLoading}
                      onClick={() => {
                        if (!listing?.parent) return;
                        userTouchedDirRef.current = true;
                        void openFolder(listing.parent);
                      }}
                      title={t('workbench.newSession.cwdUp')}
                      aria-label={t('workbench.newSession.cwdUp')}
                      className="inline-flex h-7 shrink-0 items-center gap-1.5 rounded-[7px] border border-border-color bg-bg-primary px-2.5 text-[12px] text-text-secondary transition-colors hover:bg-bg-hover hover:text-text-primary disabled:opacity-40"
                    >
                      <CornerLeftUp size={13} strokeWidth={1.5} />
                      <span>{t('workbench.newSession.cwdUp')}</span>
                    </button>
                    <input
                      type="text"
                      value={filter}
                      onChange={(e) => setFilter(e.target.value)}
                      placeholder={t('workbench.newSession.cwdFilter')}
                      data-testid="browse-filter"
                      className="h-7 min-w-0 flex-1 rounded-[7px] border border-border-color bg-bg-primary px-2.5 text-[12px] text-text-primary outline-none focus:border-[var(--sel-border)]"
                    />
                  </div>

                  <div
                    className="flex max-h-48 flex-col divide-y divide-border-color overflow-y-auto rounded-[8px] border border-border-color bg-bg-primary"
                    data-testid="browse-list"
                  >
                    {browseLoading && !listing ? (
                      <p className="px-3 py-3 text-[12px] text-text-muted">
                        {t('workbench.newSession.cwdLoading')}
                      </p>
                    ) : visibleEntries.length ? (
                      visibleEntries.map((e) => (
                        <button
                          key={e.path}
                          type="button"
                          onClick={() => {
                            userTouchedDirRef.current = true;
                            void openFolder(e.path);
                          }}
                          title={e.path}
                          className="flex h-8 w-full shrink-0 items-center gap-2.5 px-3 text-left font-mono text-[13px] text-text-secondary transition-colors hover:bg-bg-hover hover:text-text-primary"
                        >
                          <Folder size={14} className="shrink-0 text-text-muted" />
                          <span className="min-w-0 flex-1 truncate">{e.name}</span>
                          <ChevronRight size={13} className="shrink-0 text-text-dim" />
                        </button>
                      ))
                    ) : (
                      <p className="px-3 py-3 text-center text-[12px] text-text-muted">
                        {t('workbench.newSession.cwdEmpty')}
                      </p>
                    )}
                  </div>
                </div>
              ) : choices.length ? (
                <div className="flex flex-wrap items-center gap-1.5">
                  {choices.slice(0, MAX_INLINE_DIR_CHOICES).map((c) => {
                    const active = c.path === dir;
                    return (
                      <button
                        key={c.path}
                        type="button"
                        onClick={() => {
                          userTouchedDirRef.current = true;
                          setDir(c.path);
                        }}
                        title={c.path}
                        className={`inline-flex h-[25px] max-w-full items-center gap-1.5 rounded-[7px] border px-2.5 font-mono text-[12px] transition-colors ${
                          active
                            ? 'border-[var(--sel-border)] bg-[var(--sel-bg)] text-text-primary'
                            : 'border-border-color bg-bg-primary text-text-secondary hover:bg-bg-hover hover:text-text-primary'
                        }`}
                      >
                        {c.hint === 'home' ? (
                          <Home size={12} className="shrink-0 text-text-muted" />
                        ) : (
                          <Folder size={12} className="shrink-0 text-text-muted" />
                        )}
                        <span className="truncate">{withTilde(c.path)}</span>
                        {c.hint && (
                          <span className="shrink-0 font-sans text-[10px] uppercase tracking-[0.03em] text-text-dim">
                            {c.hint}
                          </span>
                        )}
                      </button>
                    );
                  })}
                </div>
              ) : null}
            </div>
          ) : null}
        </div>
      </div>
    </div>
  );
}
