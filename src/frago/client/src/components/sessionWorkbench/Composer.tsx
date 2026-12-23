/**
 * Composer — 中栏底部的输入区：文本、图片、发送。
 *
 * 发送走 `POST /api/workbench/sessions/{sid}/send`（见 `useSendToSession`），它同时收
 * 文本与图片，允许纯发图。**四家（Claude Code / opencode / codex / CoreAgent）都能发**：
 * 该续接哪一家、在哪个目录续接由服务端按会话编号判定，这一侧不按来源设闸。
 *
 * 从前这里对 opencode 与 codex 是硬闸死的，因为那条通道背后写死了一个 claude，别家的
 * 会话编号发过去不报错、而是凭空开一场新的 claude 会话。现在服务端按家族挑 driver
 * （`codex resume <id>` / `opencode -s <id>`），闸门没有存在的理由了。
 *
 * CoreAgent 那一家最后放开：它没有挂在终端里的交互界面，从前每次运行都是跑完就退出的
 * 一个进程，所以整个输入区被换成一句「这一场只能回看」。现在内核认续接——给它这一场的
 * 编号，它先把这一场的记录读回来当记忆，再接着往下想，所以这里与另外三家同一条路。
 *
 * 五条纪律：
 *
 * 1. **发完要能在中栏看到自己刚说的话。** 成功后调 `onSent`，页面把它接到记录流的
 *    `reload` 上，重新拉一次真记录。NEVER 在本地插一条假的——假的没有真实序号与出处，
 *    刷新就没了。
 * 2. **点了发送，输入框当场空出来，那句话搬到上方的气泡里。** 气泡与记录流里的「You
 *    said」同一种画法，下面挂同一串步骤名（见 `SendProgress`）：
 *
 *    | 档 | 什么意思 | 长什么样 |
 *    |---|---|---|
 *    | On its way | 请求出了门，会话里还找不到它 | 虚线框、转圈 |
 *    | Queued | 进了会话，但 agent 正忙，它排在队列上 | 中性实线框加时钟，不用绿 |
 *
 *    全部落进记录流之后留一行「↑ … moved up into the conversation · Show」交代去处。
 *
 * 3. **失败不丢字。** 输入框还空着就把这一单原样退回去，人已经在打新的字就先收着，
 *    重试重发的仍是原来那一份。错误原因照抄服务端的说法，旁边给重试。
 * 4. **图片走粘贴、拖入、选文件三条路**，发送前显示缩略图，逐个可移除。
 * 5. **正在跟哪一家说话要看得见。** 三家的会话摆在同一份清单里，输入框的占位话直接
 *    写出这一场是哪一家——发之前就知道这句话要交给谁。
 * 6. **敲 `/` 挑 skill。** 行首或空白后敲 `/` 弹出 frago 集中管理的 skill 清单（名字加一截
 *    说明），接着打的字用来筛；挑中后 `/…` 那几个字从框里抹掉，换成框里上方的一枚引用
 *    （名字加更短的一截说明），可逐个去掉。发出去只带名字，服务端把全文嵌进这句话——不走
 *    任何一家的原生写法，codex 那种把 `/名字` 当自己命令拦下的事就不会发生。
 */

import { isQueueCircuitBreakerBlockReason } from '@/ontology/runtime';
import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type DragEvent,
} from 'react';
import { useTranslation } from 'react-i18next';
import {
  AlertTriangle,
  ArrowDown,
  ArrowUp,
  Clock,
  CornerUpLeft,
  GitBranch,
  ListOrdered,
  Loader2,
  Quote,
  RotateCcw,
  ShieldAlert,
  Square,
  Trash2,
  X,
} from 'lucide-react';
import { prependRecipeReferences, useSendToSession } from '@/hooks/useSendToSession';
import { useStopSessionRun } from '@/hooks/useStopSessionRun';
import type { QueuedMessageItem } from '@/hooks/useSessionQueue';
import AttachmentStrip from '@/components/ui/AttachmentStrip';
import PromptComposerBox, {
  directiveQuery,
  mentionQuery,
  recipeQuery,
  slashQuery,
} from './PromptComposerBox';
import { useWorkbenchLabels, type SessionFamily } from '@/hooks/useWorkbenchSessions';
import type { OutboundMessage, SendTrail } from '@/hooks/useWorkbenchRecords';
import type { CallbackInboxSummary, RecipeItem, SessionDispatchesSummary } from '@/types/api';
import type { DispatchRunProjection } from '@/ontology/runtime';
import { splitAllLeadingBlocks } from '@/utils/asyncCallbackBlocks';
import { useSessionLedgerStore } from '@/stores/sessionLedgerStore';
import {
  extractPairedQuotesFromText,
  parseTextQuoteBlocks,
  serializeQuotesWithPrompt,
  stripTextQuoteBlocks,
  type ComposerQuoteItem,
} from '@/utils/textQuoteBlocks';
import CoaxialDispatchSlot from './CoaxialDispatchSlot';
import SendProgress, { resolveStepLabel } from './SendProgress';
import { TextQuoteBlocksView } from './TextQuote';

export { directiveQuery, mentionQuery, recipeQuery, slashQuery };

export interface ComposerProps {
  sessionId: string | null;
  /** 这场会话是哪一家。只用来把「在跟谁说话」写进占位话，不参与可发判定。 */
  family: SessionFamily | null;
  /**
   * 这一场此刻在跑没有。只喂上沿那条线上的小人：在跑他踱步，说完了他坐下。
   * 不参与可发判定——跑着的时候照样能插话。
   */
  running?: boolean;
  /**
   * 请求**出门那一刻**调它。发送这条接口要等整整一轮才回来（上限 180 秒），"在跑"
   * 这件事必须挂在出门那一刻，挂在回来那一刻等于整轮之内界面一动不动。交回信封编号。
   */
  onSendStart?: (text: string, attachments: number, skills?: string[]) => string | void;
  /** 意图入账后回调真实 L2 clientIntentId，供页面把 riding/quote/branch 绑定至同一单号（P1-5）。 */
  onIntentCreated?: (clientIntentId: string, text: string) => void;
  /** 发送成功后重拉记录，并把这一单的信封编号交回去让页面收掉它。 */
  onSent: (outboundId?: string) => void | Promise<void>;
  /** 没发出去。页面据此撤掉这一单的信封与"在等 agent 开口"。 */
  onSendFailed?: (outboundId?: string) => void;
  /**
   * 服务端说这一单是**排队投进去的**：那一场此刻正忙，这句话要等当前这一步结束才被读到。
   * 页面据此把信封标成「排队中」——一路显示「已发送」会让人以为话已经被接住了。
   */
  onQueued?: (outboundId?: string) => void;
  /** 那句话确实落进会话的时刻。它一变就把发送按钮放回去。 */
  deliveredAt?: number | null;
  /**
   * 已经发出、还没成为新一轮的那些消息（页面接的是记录流的 `outbound`）。
   *
   * 输入框在点发送那一刻就空了，这里是那句话此后唯一看得见的去处。空数组就什么都不画。
   */
  outbound?: OutboundMessage[];
  /**
   * 每一句话的进度（页面接的是记录流的 `trails`）。待发气泡下面、报错条里各挂一行。
   */
  trails?: SendTrail[];
  /**
   * 「↑ … moved up into the conversation · Show」里的 Show：把记录流滚到那句话。
   * 不给就不画 Show。
   */
  onShowInStream?: (recordId: string) => void;
  /**
   * 人在记录流里圈了一段话、按了「引用」交过来的那一份。
   *
   * `at` 是按下的时刻：同一段话连引两次是两件事，光比文字会把第二次吃掉。落进输入框
   * 的形状是三引号包住原话、下面一行 `>>> `，光标停在 `>>> ` 后面——引的是什么和要
   * 接着说什么，在框里一眼分得开。
   *
   * 从右栏暂存列表「填入」的那一份还带着当时写下的想法 `note`，接在 `>>> ` 后面，光标
   * 停在想法末尾——人多半是顺着那句想法往下补完决定。
   */
  quote?: { text: string; note?: string; sourceMarkId?: string; at: number } | null;
  /** 从滚动条暂存轨/浮层主动退回一条已填入草稿的暂存引用。 */
  removeQuoteByMarkId?: { markId: string; note?: string; at: number } | null;
  /** 将草稿中的引用卡片列表同步给外层，用于驱动滚动条暂存轨双向状态。 */
  onQuotesChange?: (quotes: ComposerQuoteItem[]) => void;
  /** 非轨视图 / 窄屏下在底部输入区右侧展示的「暂存 N / 已引用 N」兜底入口。 */
  stackCount?: number;
  quoteCount?: number;
  showStackPill?: boolean;
  onOpenStackSummary?: (triggerEl: HTMLElement) => void;
  /**
   * 从 FileViewer「打包批注填入对话框」送过来的整份新 prompt。
   * 直接填入输入框并展示关联存档路径提示条，供人检视后按 Send 发送。
   */
  packedPrompt?: { text: string; count: number; tracePath: string; at: number } | null;
  /**
   * 人在决定卡片上点出来的那一句答复，等着整句投出。
   *
   * 走的是跟「发送」同一条路（信封、进度、失败退回），只是不经输入框：框里人正在打的字
   * 原样留着。`at` 与引用同理——同一句答复发两次是两件事，光比文字会把第二次吃掉。
   */
  answer?: { text: string; at: number } | null;
  /**
   * 从 FileViewer「发送修改到对话」直接投出的通知消息，走与卡片答复相同的整句发送管线，
   * 不覆盖用户正在输入框里编写的草稿。
   */
  directSend?: { text: string; at: number } | null;
  /**
   * 输入框上方那一行原地提示，与「↑ … moved up into the conversation · Show」同一个位置、同一种
   * 写法。起分支之后用它说「已在新会话处理：<标题> · 打开」，起失败时换成失败原因。
   * 页面切走会话或人点了关闭，页面就把它撤掉。
   */
  notice?: ComposerNotice | null;
  /**
   * 按下「带回主线」。只有分支会话、而且它的原会话还在清单里时页面才给，不给就不画。
   * 切回原会话、把最后一段回复按引用格式填进去都由页面做，这里只是一颗按钮。
   */
  onBringBack?: () => void;
  /**
   * 会话自有消息队列里的待发消息（按先进先出顺序排列，首项为最早一条）。
   */
  queueItems?: QueuedMessageItem[];
  /** 检测到末尾 `[end, end-5]` 轮会话存在未作答的交互卡时为 true，暂停自动注入。 */
  queueBlockedByCard?: boolean;
  /** 队列是否因打断重建而处于挂起态（暂不允许自动出队）。 */
  queueSuspended?: boolean;
  /** 队列/发送链路透传的结构化阻塞原因码。 */
  queueBlockReason?: string | null;
  /** 打断并发送成功后回调（用于刷新队列与会话列表）。 */
  onInterruptSent?: () => void | Promise<void>;
  /** 点击纯「停止」按钮成功中止当前运行后回调（用于刷新会话列表与状态）。 */
  onStopped?: () => void | Promise<void>;
  /**
   * 把当前输入区的内容加入会话自有消息队列（不在 agent 执行过程中发进其原生运行队列）。
   */
  onEnqueue?: (
    text: string,
    images: string[],
    documents: { name: string; data: string }[],
    skills: string[],
    employees?: string[]
  ) => Promise<unknown>;
  /** 从会话自有消息队列中删除指定消息。 */
  onRemoveQueueItem?: (itemId: string) => void | Promise<unknown>;
  /** 调整会话自有消息队列中的顺序。 */
  onMoveQueueItem?: (itemId: string, direction: 'up' | 'down') => void | Promise<unknown>;
  /** 输入区上方的异步回执只读收件箱摘要（与 Next Task 人类队列物理分轨）。 */
  callbackInbox?: CallbackInboxSummary | null;
  /** 当存在待拍板决策卡时置为 true，收件箱与运行中子会话清单收拢为卡外低扰动单行提示。 */
  callbackHolding?: boolean;
  /** 输入区上方同轴「运行中子会话清单」权威投影（与 CallbackInboxSlot 同轴单栏合并）。 */
  dispatches?: SessionDispatchesSummary | null;
  /** 在底栏抽屉点击「定位 ↑」时滚回流内对应派遣过程卡片。 */
  onLocateDispatch?: (jobId: string) => void;
  /** 在底栏抽屉点击「跳入 → / 去拍板 →」时打开子会话。 */
  onJumpDispatch?: (sessionId: string, dispatch: DispatchRunProjection) => void;
  /** 在底栏抽屉二次确认停止子会话时调用。 */
  onStopDispatch?: (dispatch: DispatchRunProjection) => Promise<unknown> | void;
  /**
   * 布局模式：
   * - 'floating'（默认）：用于会话详情页底部，移除实体分割线并带顶部 Scrim 渐变遮罩
   * - 'embedded'：用于 VibeTeamingPage 左栏底部等已由外层提供分割线与上下提示行的嵌入容器
   */
  layout?: 'floating' | 'embedded';
  /** 新建会话提交后的 1–3s 准备空窗期（sessionId 尚为 null）：保持真实输入框可打字草拟，就绪后自动放行。 */
  launchPending?: boolean;
  /** 历史已停用底座归档会话只读态：复用既有中性 ComposerNotice 温和拦截续发与入队，不新增第三套视觉容器。 */
  readOnly?: boolean;
  /** 只读态自定义温和提示文案（缺省时走双语词表默认只读文案）。 */
  readOnlyNoticeText?: string | null;
  /** 空输入框选中带界面配方时原地展开留背影保活浮层。 */
  onOpenRecipeOverlay?: (recipe: RecipeItem) => void;
}

/** 输入框上方那一行原地提示。 */
export interface ComposerNotice {
  text: string;
  /** error＝起失败了，字走报错色；plain＝中性。 */
  tone?: 'plain' | 'error';
  /** 行尾的动作（「打开」）。不给就不画。 */
  actionLabel?: string;
  onAction?: () => void;
  onDismiss?: () => void;
}

/** 输入框右下角常驻的三个数。取不到的那一项是 null，逐项决定显不显示。 */
export interface ComposerUsage {
  /** 当前模型。中途切过模型，这里是最后一条带模型名的记录报的那个。 */
  model: string;
  /** 上下文水位。null = 这场还没留下用量刻度。 */
  context: number | null;
  /** 这场一路烧掉的累计。null = 同上。 */
  total: number | null;
}

/**
 * 这场会话为什么发不出去。可发时返回 null，发不出去时返回**词表里的键**，取字由界面做。
 *
 * 现在只剩「一场都没选」这一条：三家都发得出去，来源不再是闸门。判定在打字之前就做完，
 * 理由直接写在界面上——「发不出去」和「为什么发不出去」得同时给，只禁用不说明，人只会
 * 以为界面坏了。
 *
 * 会话记录被删掉、目录查不出来这类情况在这一侧判不出来（要问各家的档案），由服务端在
 * 发送那一刻回 409 说明原因，走的是错误提示那条路，NEVER 在这里靠猜提前闸死。
 */
export function blockReason(sessionId: string | null): string | null {
  if (!sessionId) return 'workbench.composer.blockedNoSession';
  return null;
}

/** 走多快，每秒多少像素。慢到眼角能忽略它，快到人偶尔看一眼会发现它换了地方。 */
const WALK_SPEED = 24;

/**
 * 输入区上沿那条线上站着的一个人。
 *
 * agent 在跑，他就在这条线上来回踱步；这一轮说完了，他就地坐下打盹。它不表达任何
 * 新状态——「在跑」左栏与记录流早就说过了——它只是把那条一直亮着的横线变成一件
 * 有人气的东西。
 *
 * 两条实现上的约束：
 *
 * 1. **随机走动不能靠 CSS。** keyframes 的路线在写下的那一刻就定死了，来回都是同一段。
 *    这里由 JS 每走完一段临时抽一个新落点、按距离算这一段走多久，位移交给 transition
 *    去补——于是每一段的远近、快慢、朝向都不一样。
 * 2. **停下来要停在当下站的地方。** 位移正走到一半时状态变了，直接把目标位置清零他会
 *    瞬移回原点。所以停的那一刻先量一次他此刻在屏幕上的横坐标，把它当作坐下的位置。
 */
function LineWalker({
  walking,
  insetClass = 'inset-x-0',
}: {
  walking: boolean;
  insetClass?: string;
}) {
  const lane = useRef<HTMLDivElement>(null);
  const mark = useRef<HTMLSpanElement>(null);
  const posRef = useRef(16);
  const [x, setX] = useState(16);
  const [facing, setFacing] = useState(1);
  const [seconds, setSeconds] = useState(0);

  useEffect(() => {
    if (!walking) return;
    let timer: ReturnType<typeof setTimeout>;
    const step = () => {
      const width = lane.current?.clientWidth ?? 320;
      const target = Math.random() * Math.max(40, width - 24);
      const distance = Math.abs(target - posRef.current);
      const span = Math.max(0.5, distance / WALK_SPEED);
      setFacing(target >= posRef.current ? 1 : -1);
      posRef.current = target;
      setSeconds(span);
      setX(target);
      // 走完一段站着发会儿呆再挑下一个落点，不然就成了没有停顿的机器往返。
      timer = setTimeout(step, span * 1000 + 400 + Math.random() * 1600);
    };
    timer = setTimeout(step, 300);
    return () => clearTimeout(timer);
  }, [walking]);

  useEffect(() => {
    if (walking) return;
    const el = mark.current;
    const laneEl = lane.current;
    if (!el || !laneEl) return;
    const here = el.getBoundingClientRect().left - laneEl.getBoundingClientRect().left;
    posRef.current = here;
    setSeconds(0);
    setX(here);
  }, [walking]);

  return (
    <div
      ref={lane}
      aria-hidden
      data-testid="composer-walker"
      data-walking={walking ? 'yes' : 'no'}
      className={`pointer-events-none absolute ${insetClass} top-0 z-10 h-0 select-none`}
    >
      <span
        ref={mark}
        className="absolute bottom-[-1px] leading-none will-change-transform"
        style={{
          transform: `translateX(${x}px)`,
          transition: seconds ? `transform ${seconds}s linear` : 'none',
        }}
      >
        {/* 朝向与姿势必须分两层：两者都是 transform，摞在同一个元素上后写的那个会把先写的
            整条抹掉——他一坐下，朝哪边就没人管了。 */}
        <span className="inline-block" style={{ transform: `scaleX(${facing})` }}>
          <span className="composer-walker-sprite block" data-pose={walking ? 'walk' : 'rest'} />
        </span>
      </span>
    </div>
  );
}

export default function Composer({
  sessionId,
  family,
  running = false,
  onSendStart,
  onIntentCreated,
  onSent,
  onSendFailed,
  onQueued,
  deliveredAt,
  outbound = [],
  trails = [],
  onShowInStream,
  quote = null,
  removeQuoteByMarkId = null,
  onQuotesChange,
  stackCount = 0,
  quoteCount = 0,
  showStackPill = false,
  onOpenStackSummary,
  packedPrompt = null,
  answer = null,
  directSend = null,
  notice = null,
  onBringBack,
  queueItems = [],
  queueBlockedByCard = false,
  queueSuspended = false,
  queueBlockReason = null,
  onInterruptSent,
  onStopped,
  onEnqueue,
  onRemoveQueueItem,
  onMoveQueueItem,
  callbackInbox = null,
  callbackHolding = false,
  dispatches = null,
  onLocateDispatch,
  onJumpDispatch,
  onStopDispatch,
  layout = 'floating',
  launchPending = false,
  readOnly = false,
  readOnlyNoticeText = null,
  onOpenRecipeOverlay,
}: ComposerProps) {
  const { t, i18n } = useTranslation();
  const { familyLabel } = useWorkbenchLabels();
  const blocked = readOnly ? 'workbench.composer.readOnlyDisabledHarness' : blockReason(sessionId);
  const effectiveNotice: ComposerNotice | null = useMemo(() => {
    if (readOnly) {
      return {
        text: readOnlyNoticeText || t('workbench.composer.readOnlyDisabledHarness'),
        tone: 'plain',
      };
    }
    return notice ?? null;
  }, [notice, readOnly, readOnlyNoticeText, t]);
  const composerBusy = Boolean(running);
  const [queueError, setQueueError] = useState<string | null>(null);
  const [interruptConfirmOpen, setInterruptConfirmOpen] = useState(false);
  const [isExpanded, setIsExpanded] = useState(false);
  const [armedForReady, setArmedForReady] = useState(false);
  const [focusQuoteSignal, setFocusQuoteSignal] = useState<{ id: string; seq: number } | null>(
    null
  );
  const focusQuoteSeqRef = useRef(0);
  const humanQueueItems = useMemo(
    () =>
      queueItems.filter((item) => {
        const raw = item.text ?? '';
        if (!raw) return true;
        const { text: stripped, callbacks } = splitAllLeadingBlocks(raw);
        if (callbacks.length > 0 && !stripped.trim()) return false;
        if (/^\s*<frago-async-callbacks?\b/i.test(raw)) return false;
        return true;
      }),
    [queueItems]
  );
  const {
    text,
    setText,
    images,
    documents,
    addFiles,
    removeImage,
    removeDocument,
    restoreAttachments,
    skills: picked,
    addSkill,
    removeSkill,
    employees: pickedEmployees,
    addEmployee,
    removeEmployee,
    recipes: pickedRecipes,
    addRecipe,
    removeRecipe,
    quotes,
    addQuote,
    updateQuoteNote,
    removeQuote,
    removeQuoteByMarkId: removeQuoteItemByMarkId,
    clearQuotes,
    sending,
    error,
    serverBlockReason,
    canSend,
    send,
    interruptSend,
    retry,
    sendText,
    held,
  } = useSendToSession(sessionId, {
      enabled: !blocked,
      onSendStart,
      onIntentCreated,
      onSent,
      onSendFailed,
      onQueued,
      onInterruptSent: () => onInterruptSent?.(),
      deliveredAt,
    });

  useEffect(() => {
    setQueueError(null);
    setInterruptConfirmOpen(false);
  }, [sessionId]);

  const { phase: stopPhase, run: runStopSession } = useStopSessionRun(sessionId);
  const stopping = stopPhase === 'stopping';

  const hasDraft = Boolean(
    text.trim() ||
      quotes.length > 0 ||
      images.length > 0 ||
      documents.length > 0 ||
      picked.length > 0 ||
      pickedEmployees.length > 0 ||
      pickedRecipes.length > 0
  );

  useEffect(() => {
    if ((!composerBusy || !hasDraft) && interruptConfirmOpen) {
      setInterruptConfirmOpen(false);
    }
  }, [composerBusy, hasDraft, interruptConfirmOpen]);

  const handleStopRun = useCallback(async () => {
    if (!sessionId || stopping) return;
    setQueueError(null);
    const next = await runStopSession(true);
    if (next === 'stopped' || next === 'absent') {
      await onStopped?.();
    } else if (next === 'failed') {
      setQueueError(t('workbench.composer.stopFailed'));
    }
  }, [sessionId, stopping, runStopSession, onStopped, t]);

  const showStopOnly = Boolean(composerBusy && !hasDraft && !sending && !blocked && !launchPending);
  const canEnqueue = Boolean(!blocked && sessionId && onEnqueue && hasDraft);
  const primaryCanSubmit = launchPending
    ? hasDraft
    : composerBusy && onEnqueue
      ? canEnqueue
      : canSend;
  const primarySubmitting = launchPending ? false : composerBusy && onEnqueue ? false : sending;

  const handleEnqueue = useCallback(async () => {
    if (!sessionId || !onEnqueue || !hasDraft) return;
    const rawDraftText = text.trim();
    const draftQuotes = [...quotes];
    const draftRecipes = [...pickedRecipes];
    const draftText = prependRecipeReferences(
      serializeQuotesWithPrompt(draftQuotes, rawDraftText),
      draftRecipes
    );
    const draftImages = [...images];
    const draftDocs = [...documents];
    const draftSkills = [...picked];
    const draftEmployees = [...pickedEmployees];
    setQueueError(null);
    setPackedBanner(null);
    setText('');
    textRef.current = '';
    clearQuotes();
    for (const sk of draftSkills) removeSkill(sk.name);
    for (const emp of draftEmployees) removeEmployee(emp.member_post_id);
    for (const rec of draftRecipes) removeRecipe(rec.name);
    for (const im of draftImages) removeImage(im.id);
    for (const doc of draftDocs) removeDocument(doc.id);
    try {
      if (draftEmployees.length > 0) {
        await onEnqueue(
          draftText,
          draftImages.map((im) => im.dataUrl),
          draftDocs.map((d) => ({ name: d.name, data: d.dataUrl })),
          draftSkills.map((s) => s.name),
          draftEmployees.map((e) => e.member_post_id)
        );
      } else {
        await onEnqueue(
          draftText,
          draftImages.map((im) => im.dataUrl),
          draftDocs.map((d) => ({ name: d.name, data: d.dataUrl })),
          draftSkills.map((s) => s.name)
        );
      }
    } catch {
      // P0-3 修复：排队失败已写入 L3 账本并由单一 ComposerNotice 走双语大白话展示，此处仅无损恢复草稿/附件/引用
      if (!textRef.current.trim()) {
        setText(rawDraftText);
      }
      for (const q of draftQuotes) {
        addQuote(q.text, q.sourceMarkId, {
          ...(q.note !== undefined ? { note: q.note } : {}),
          ...(q.sourceFile ? { sourceFile: q.sourceFile } : {}),
        });
      }
      for (const sk of draftSkills) addSkill(sk);
      for (const emp of draftEmployees) addEmployee(emp);
      for (const rec of draftRecipes) addRecipe(rec);
      restoreAttachments(draftImages, draftDocs);
    }
  }, [
    sessionId,
    onEnqueue,
    hasDraft,
    text,
    quotes,
    images,
    documents,
    picked,
    pickedEmployees,
    pickedRecipes,
    setText,
    clearQuotes,
    addQuote,
    removeSkill,
    removeEmployee,
    removeRecipe,
    removeImage,
    removeDocument,
    restoreAttachments,
    addSkill,
    addEmployee,
    addRecipe,
  ]);

  const handlePrimarySubmit = useCallback(async () => {
    if (launchPending) {
      if (hasDraft) setArmedForReady(true);
      return;
    }
    if (composerBusy && onEnqueue) {
      await handleEnqueue();
      return;
    }
    await send(composerBusy ? { wait: false } : { wait: true });
  }, [launchPending, hasDraft, composerBusy, onEnqueue, handleEnqueue, send]);

  // 编号就绪（退出 launchPending 且拿到真 sessionId）后，若用户空窗期已点发送则自动放行（或接入 Next Task 排队）
  useEffect(() => {
    if (!launchPending && sessionId && armedForReady) {
      setArmedForReady(false);
      if (hasDraft) {
        void handlePrimarySubmit();
      }
    }
  }, [launchPending, sessionId, armedForReady, hasDraft, handlePrimarySubmit]);

  useEffect(() => {
    if (!launchPending && !sessionId) {
      setArmedForReady(false);
    }
  }, [launchPending, sessionId]);

  const handleExecuteInterrupt = useCallback(async () => {
    if (!composerBusy || !hasDraft || sending) return;
    setInterruptConfirmOpen(false);
    await interruptSend();
  }, [composerBusy, hasDraft, sending, interruptSend]);

  const effectiveBlockCode = serverBlockReason || queueBlockReason || null;
  const effectiveBlockMessage = useMemo(() => {
    // 直发失败错误条（composer-error）已展示时，不重复叠出 composer-server-block-reason，
    // 且严禁把队列熔断专属文案误用于直发失败场景。
    if (error) return null;
    if (!effectiveBlockCode || effectiveBlockCode === 'running') return null;
    if (isQueueCircuitBreakerBlockReason(effectiveBlockCode)) {
      // 故障熔断文案仅归属真实队列熔断态（queueBlockReason）；直发残留的 serverBlockReason 不得借壳展示队列恢复文案。
      if (!isQueueCircuitBreakerBlockReason(queueBlockReason)) return null;
      // 故障熔断提示统一复用既有 ComposerNotice 槽位（含「恢复队列」动作按钮）；
      // 已通过 ComposerNotice 承接时避免重复叠加，未传 notice 时也绝不裸露英文内部码。
      return notice ? null : t(`workbench.composer.blockReasons.${queueBlockReason}`);
    }
    const knownKeys = [
      'pending_decision_card',
      'queue_suspended',
      'inject_locked',
      'session_missing',
      'no_binding_to_resume',
      'borrowed_terminal_protected',
    ];
    if (knownKeys.includes(effectiveBlockCode)) {
      return t(`workbench.composer.blockReasons.${effectiveBlockCode}`);
    }
    // 未登记的后端内部 block_reason 一律静默兜底，绝不向界面裸显英文码（R3-C5）。
    return null;
  }, [effectiveBlockCode, error, notice, queueBlockReason, t]);
  /**
   * 引用刚落进来时光标该停在哪。
   *
   * 文字是 React 画上去的，这一刻框里还是旧内容，当场挪光标会挪到一个还不存在的位置上。
   * 先把落点记在这里，等新内容画完那一帧再动。
   */
  const caretTo = useRef<number | null>(null);
  // 引用要接在此刻框里已有的内容后面。效应只盯「按了引用」那一刻，闭包里的 text 停在
  // 更早的一帧上，拿它拼会把人这中间打的字抹掉。
  const textRef = useRef(text);
  textRef.current = text;
  const [dragging, setDragging] = useState(false);
  const attachCount = images.length + documents.length;
  const trailOf = new Map(trails.map((tr) => [tr.id, tr]));
  /**
   * 气泡全部落进记录流之后，输入框上方留一行交代它们去了哪。
   *
   * 数的是**这一批**：从上一次输入框上方空着算起发出的那几句。下一次发送或换会话时
   * 这一行消失——那时上方又有了新的气泡，或者说的已是另一场。
   */
  const [movedUp, setMovedUp] = useState<string[]>([]);
  const batch = useRef<string[]>([]);
  const outboundIds = outbound.map((m) => m.id).join(',');
  // 换会话先清——这一条必须排在下面那条前面：挂载那一拍两条都跑，排在后面会把刚记下的
  // 这一批一起清掉
  useEffect(() => {
    batch.current = [];
    setMovedUp([]);
  }, [sessionId]);
  useEffect(() => {
    if (outbound.length) {
      if (!batch.current.length) setMovedUp([]);
      for (const m of outbound) if (!batch.current.includes(m.id)) batch.current.push(m.id);
      return;
    }
    if (!batch.current.length) return;
    const landed = batch.current.filter((id) => {
      const tr = trails.find((x) => x.id === id);
      return tr && tr.recordId && tr.steps.failed === undefined && !tr.expired;
    });
    batch.current = [];
    setMovedUp(landed);
    // 只在气泡清单变化时判一次；进度随后的变化不该让这一行闪
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [outboundIds]);
  const movedTarget = movedUp
    .map((id) => trails.find((tr) => tr.id === id)?.recordId)
    .find((rid): rid is string => Boolean(rid));
  /** 刚失败的那一份：报错条里画它的步骤链。 */
  const failedTrail = error
    ? [...trails].reverse().find((tr) => tr.steps.failed !== undefined)
    : undefined;

  // 同步草稿引用卡片变化给外层（用于驱动滚动条暂存轨双向「已填入/待处理」切换）
  const onQuotesChangeRef = useRef(onQuotesChange);
  onQuotesChangeRef.current = onQuotesChange;
  useEffect(() => {
    onQuotesChangeRef.current?.(quotes);
  }, [quotes]);

  // 引用落进输入框：结构化挂载为顶部引用卡片（100% 复用 DirectiveQuote 样式契约），
  // 若带暂存想法（note），想法进入打字区供人继续编辑；同一段话连引两次也是两次，靠的是按下的时刻。
  const lastQuoteAt = useRef(0);
  const lastRemoveMarkAt = useRef(0);
  useEffect(() => {
    lastQuoteAt.current = 0;
    lastRemoveMarkAt.current = 0;
  }, [sessionId]);
  const quoteAt = quote?.at ?? 0;
  const quoteText = quote?.text ?? '';
  const quoteNote = quote?.note ?? '';
  const quoteSourceMarkId = quote?.sourceMarkId;
  useEffect(() => {
    // 时刻为 0 表示这一场还没有人引用过任何东西。
    if (!quoteText || !quoteAt || lastQuoteAt.current === quoteAt) return;
    lastQuoteAt.current = quoteAt;
    const trimmedNote = quoteNote.trim();
    const addedId = addQuote(
      quoteText,
      quoteSourceMarkId,
      trimmedNote ? { note: trimmedNote } : undefined
    );
    if (addedId) {
      setFocusQuoteSignal({ id: addedId, seq: (focusQuoteSeqRef.current += 1) });
    }
  }, [quoteAt, quoteText, quoteNote, quoteSourceMarkId, addQuote]);

  useEffect(() => {
    if (quotes.length === 0) {
      setFocusQuoteSignal(null);
    }
  }, [quotes.length]);

  const removeMarkId = removeQuoteByMarkId?.markId ?? '';
  const removeMarkNote = removeQuoteByMarkId?.note ?? '';
  const removeMarkAt = removeQuoteByMarkId?.at ?? 0;
  useEffect(() => {
    if (!removeMarkId || !removeMarkAt || lastRemoveMarkAt.current === removeMarkAt) return;
    lastRemoveMarkAt.current = removeMarkAt;
    removeQuoteItemByMarkId(removeMarkId);
    const trimmedNote = removeMarkNote.trim();
    if (trimmedNote && textRef.current.trim() === trimmedNote) {
      setText('');
    }
  }, [removeMarkId, removeMarkNote, removeMarkAt, removeQuoteItemByMarkId, setText]);

  // 文档批注打包填入输入框：附带可溯源存档路径条，供人检视或补充后按 Send 发送。
  const [packedBanner, setPackedBanner] = useState<{ count: number; tracePath: string } | null>(
    null
  );
  const lastPackedAt = useRef(0);
  useEffect(() => {
    lastPackedAt.current = 0;
    setPackedBanner(null);
  }, [sessionId]);
  useEffect(() => {
    if (sending) setPackedBanner(null);
  }, [sending]);
  const packedAt = packedPrompt?.at ?? 0;
  const packedText = packedPrompt?.text ?? '';
  const packedCount = packedPrompt?.count ?? 0;
  const packedTrace = packedPrompt?.tracePath ?? '';
  useEffect(() => {
    if (!packedText || !packedAt || lastPackedAt.current === packedAt) return;
    lastPackedAt.current = packedAt;
    const extracted = extractPairedQuotesFromText(packedText);
    if (extracted.hasQuotes) {
      for (const q of extracted.quotes) {
        addQuote(q.text, undefined, {
          ...(q.note ? { note: q.note } : {}),
          ...(q.sourceFile ? { sourceFile: q.sourceFile } : {}),
        });
      }
      const remaining = extracted.summary;
      caretTo.current = remaining.length;
      setText(remaining);
    } else {
      caretTo.current = packedText.length;
      setText(packedText);
    }
    setPackedBanner({ count: packedCount, tracePath: packedTrace });
  }, [packedAt, packedText, packedCount, packedTrace, addQuote, setText]);

  // L3 账本结构化草稿预填出口（P1-1：if_empty 模式严禁覆盖用户正在输入的草稿）
  const pendingPrefillSeq = useSessionLedgerStore((state) =>
    sessionId ? state.sessionsById[sessionId]?.pendingDraftPrefill?.seq ?? 0 : 0
  );
  useEffect(() => {
    if (!sessionId || !pendingPrefillSeq) return;
    const prefill = useSessionLedgerStore.getState().consumeDraftPrefill(sessionId);
    if (!prefill || !prefill.text) return;
    if (prefill.mode === 'if_empty' && textRef.current.trim()) return;
    caretTo.current = prefill.text.length;
    setText(prefill.text);
  }, [sessionId, pendingPrefillSeq, setText]);

  // 卡片答复整句投出。时刻为 0 表示这一场还没点过卡片；记下已消费的序号，防止重挂载或同帧重渲染重复投出。
  const lastAnswerAt = useRef(0);
  const lastDirectSendAt = useRef(0);
  useEffect(() => {
    lastAnswerAt.current = 0;
    lastDirectSendAt.current = 0;
  }, [sessionId]);
  const answerAt = answer?.at ?? 0;
  const answerText = answer?.text ?? '';
  useEffect(() => {
    if (!answerText || !answerAt || lastAnswerAt.current === answerAt) return;
    lastAnswerAt.current = answerAt;
    void sendText(answerText);
    // 只盯「点了卡片」那一刻；sendText 换了引用不是又点了一次
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [answerAt, answerText]);

  const directSendAt = directSend?.at ?? 0;
  const directSendText = directSend?.text ?? '';
  useEffect(() => {
    if (!directSendText || !directSendAt || lastDirectSendAt.current === directSendAt) return;
    lastDirectSendAt.current = directSendAt;
    void sendText(directSendText);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [directSendAt, directSendText]);

  const takeFiles = useCallback(
    (files: FileList | File[] | null) => {
      if (!files || files.length === 0) return;
      void addFiles(files);
    },
    [addFiles]
  );

  const handleDrop = useCallback(
    (e: DragEvent<HTMLDivElement>) => {
      e.preventDefault();
      setDragging(false);
      if (blocked && !launchPending) return;
      takeFiles(e.dataTransfer?.files ?? null);
    },
    [blocked, launchPending, takeFiles]
  );

  const isFloating = layout === 'floating';

  return (
    <div
      data-testid="composer"
      data-layout={layout}
      onDragOver={(e) => {
        e.preventDefault();
        if (!blocked || launchPending) setDragging(true);
      }}
      onDragLeave={() => setDragging(false)}
      onDrop={handleDrop}
      className={`relative shrink-0 bg-bg-primary ${
        isFloating ? 'wb-composer-floating z-20 pb-3 pt-1' : 'px-3.5 py-2.5'
      } ${dragging ? 'bg-bg-hover' : ''}`}
    >
      {isFloating ? (
        <div
          aria-hidden
          className="wb-composer-scrim pointer-events-none absolute inset-x-0 -top-5 h-5"
        />
      ) : null}

      {/* 输入框跟上面的记录流同宽、同边距：两者共享 --detail-gutter-l/r 与 --stream-sbw，在 960px 居中阅读列内齐平。 */}
      <div className="wb-composer-inner mx-auto flex w-full max-w-[960px] min-w-0 flex-col gap-2">
        {blocked && !launchPending ? (
          <p
            data-testid="composer-blocked"
            className="rounded-[8px] bg-bg-subtle px-3 py-2 text-[12px] text-text-secondary"
          >
            {t(blocked)}
          </p>
        ) : null}

        {error ? (
          <div
            data-testid="composer-error"
            className="flex items-start gap-2 rounded-[8px] bg-bg-subtle px-3 py-2 text-[12px] text-accent-error"
          >
            <span className="flex min-w-0 flex-1 flex-col gap-0.5">
              <span className="break-words">
                {t('workbench.composer.sendFailed', { reason: error })}
              </span>
              {failedTrail ? <SendProgress trail={failedTrail} /> : null}
              <span data-testid="composer-kept" className="text-[11px] text-text-muted">
                {held ? t('workbench.composer.heldForRetry') : t('workbench.composer.textIsBack')}
              </span>
            </span>
            <button
              type="button"
              data-testid="composer-retry"
              onClick={() => void retry()}
              disabled={!canSend}
              className="flex shrink-0 items-center gap-1 rounded-[6px] border border-border-color px-2 py-[2px] text-text-secondary hover:bg-bg-hover disabled:opacity-40"
            >
              <RotateCcw size={11} />
              {t('workbench.composer.retry')}
            </button>
          </div>
        ) : null}

        {queueError ? (
          <div
            data-testid="composer-queue-error"
            className="flex items-center justify-between gap-2 rounded-[8px] bg-bg-subtle px-3 py-2 text-[12px] text-accent-error"
          >
            <span className="min-w-0 flex-1 break-words">
              {t('workbench.composer.sendFailed', { reason: queueError })}
            </span>
            <button
              type="button"
              onClick={() => setQueueError(null)}
              className="flex h-4 w-4 shrink-0 items-center justify-center rounded-[4px] text-text-muted hover:text-text-primary"
            >
              <X size={11} />
            </button>
          </div>
        ) : null}

        {effectiveBlockMessage ? (
          <div
            data-testid="composer-server-block-reason"
            className="flex items-center gap-2 rounded-[8px] bg-bg-subtle px-3 py-1.5 text-[12px] text-text-secondary"
          >
            <ShieldAlert size={13} className="shrink-0 text-accent-warning" />
            <span className="min-w-0 flex-1 break-words">{effectiveBlockMessage}</span>
          </div>
        ) : null}

        {/* 会话自有消息队列：只要存在人类排队任务即始终展示（包括空闲态切回时），
            物理隔离纯异步回执块，避免切换会话后排队任务隐身不可见。 */}
        {humanQueueItems.length > 0 ? (
          <div
            data-testid="session-message-queue"
            data-blocked-by-card={queueBlockedByCard ? 'yes' : 'no'}
            data-queue-suspended={queueSuspended ? 'yes' : 'no'}
            data-system-callback-count="0"
            className="nt-queue-bar"
          >
            <div className="nt-queue-head">
              <div className="flex min-w-0 items-center gap-1.5">
                <span className="nt-queue-title">
                  <ListOrdered size={13} className="shrink-0 text-text-secondary" />
                  <span>{t('workbench.queue.title')}</span>
                </span>
                <span
                  data-testid="session-queue-count"
                  className="shrink-0 text-[12px] font-medium text-text-secondary"
                >
                  {t('workbench.queue.countShort', { n: humanQueueItems.length })}
                </span>
              </div>
              <span
                data-testid="session-queue-status"
                className={`flex min-w-0 items-center gap-1 text-[11px] ${
                  queueBlockedByCard || queueSuspended ? 'text-accent-warning' : 'text-text-muted'
                }`}
              >
                {queueBlockedByCard || queueSuspended ? (
                  <ShieldAlert size={12} className="shrink-0 text-accent-warning" />
                ) : (
                  <Clock size={12} className="shrink-0 text-text-muted" />
                )}
                <span className="truncate">
                  {queueBlockedByCard
                    ? t('workbench.queue.blockedByCard')
                    : queueSuspended
                      ? isQueueCircuitBreakerBlockReason(queueBlockReason)
                        ? t('workbench.queue.circuitBreakerPausedHint')
                        : t('workbench.queue.suspendedHint')
                      : t('workbench.queue.waitingForTurn')}
                </span>
              </span>
            </div>

            <div className="nt-queue-items">
              {humanQueueItems.map((item, idx) => {
                const isOptimistic = Boolean(item.optimistic);
                const settledCount = humanQueueItems.filter((it) => !it.optimistic).length;
                return (
                <div
                  key={item.id}
                  data-testid="session-queue-item"
                  data-task-kind="human"
                  data-earliest={idx === 0 ? 'yes' : 'no'}
                  data-optimistic={isOptimistic ? 'yes' : 'no'}
                  className={`nt-queue-item${isOptimistic ? ' opacity-75' : ''}`}
                >
                  <span className="nt-queue-idx">#{idx + 1}</span>
                  {item.skills?.map((name) => (
                    <span
                      key={name}
                      className="shrink-0 font-mono text-[11px] text-text-secondary"
                    >
                      /{name}
                    </span>
                  ))}
                  <span className="nt-queue-text">
                    {(item.text ? stripTextQuoteBlocks(item.text) : '') ||
                      (item.skills?.length ? '' : t('workbench.composer.attachmentsOnly'))}
                  </span>
                  {item.attachments > 0 ? (
                    <span className="shrink-0 text-[11px] text-text-muted">
                      {t('workbench.composer.outboundAttachments', { n: item.attachments })}
                    </span>
                  ) : null}
                  {isOptimistic ? (
                    <span
                      data-testid="session-queue-optimistic-status"
                      className="flex shrink-0 items-center gap-1 text-[11px] text-text-muted"
                    >
                      <Loader2 size={11} className="shrink-0 animate-spin" />
                      <span>{t('workbench.queue.enqueuing')}</span>
                    </span>
                  ) : (
                    <>
                      {onMoveQueueItem && settledCount > 1 ? (
                        <div className="flex shrink-0 items-center gap-0.5">
                          <button
                            type="button"
                            data-testid={`session-queue-up-${idx}`}
                            disabled={idx === 0}
                            title={t('workbench.queue.moveUp')}
                            aria-label={t('workbench.queue.moveUp')}
                            onClick={() => void onMoveQueueItem(item.id, 'up')}
                            className="flex h-5 w-5 items-center justify-center rounded-[4px] text-text-muted hover:bg-bg-hover hover:text-text-primary disabled:opacity-30"
                          >
                            <ArrowUp size={11} />
                          </button>
                          <button
                            type="button"
                            data-testid={`session-queue-down-${idx}`}
                            disabled={idx === settledCount - 1}
                            title={t('workbench.queue.moveDown')}
                            aria-label={t('workbench.queue.moveDown')}
                            onClick={() => void onMoveQueueItem(item.id, 'down')}
                            className="flex h-5 w-5 items-center justify-center rounded-[4px] text-text-muted hover:bg-bg-hover hover:text-text-primary disabled:opacity-30"
                          >
                            <ArrowDown size={11} />
                          </button>
                        </div>
                      ) : null}
                      {onRemoveQueueItem ? (
                        <button
                          type="button"
                          data-testid="session-queue-delete"
                          title={t('workbench.queue.remove')}
                          aria-label={t('workbench.queue.remove')}
                          onClick={() => void onRemoveQueueItem(item.id)}
                          className="nt-queue-rm"
                        >
                          <Trash2 size={11} />
                          <span>{t('workbench.queue.remove')}</span>
                        </button>
                      ) : null}
                    </>
                  )}
                </div>
                );
              })}
            </div>
          </div>
        ) : null}

        <AttachmentStrip
          images={images}
          documents={documents}
          onRemoveImage={removeImage}
          onRemoveDocument={removeDocument}
          idPrefix="composer"
        />

        {/* 待发的气泡：已经点了发送、还没落进记录流的那几句，与记录流里的「You said」
            同一种画法，下面挂同一串步骤名。两档的分野是**它进没进这场会话**：
            On its way＝请求出了门、会话里还找不到它（虚线框、转圈）；Queued＝进来了但
            agent 正忙，排在队列上（中性实线框加时钟）。都不用绿——排队不是成功，也不是
            动作，这一屏的实心绿只给 Send。标题已经说了当前这一档，步骤链只留之前走过的，
            刚发出时整行不画。 */}
        {outbound.length ? (
          <div className="flex flex-col gap-1.5">
            {outbound.map((msg) => {
              const queued = msg.state === 'queued';
              const trail = trailOf.get(msg.id);
              const parsedOutbound = msg.text ? parseTextQuoteBlocks(msg.text) : null;
              return (
                <div
                  key={msg.id}
                  data-testid="composer-outbound"
                  data-state={msg.state}
                  className={`flex min-w-0 flex-col gap-1 rounded-[10px] bg-bg-subtle px-3 py-2 ${
                    queued ? 'border border-border-strong' : 'border border-dashed border-border-strong'
                  }`}
                >
                  <div className="flex min-w-0 items-center gap-2">
                    {queued ? (
                      <Clock size={13} className="shrink-0 text-text-muted" />
                    ) : (
                      <Loader2 size={13} className="shrink-0 animate-spin text-text-muted" />
                    )}
                    <span className="shrink-0 text-[11px] font-medium text-text-secondary">
                      {resolveStepLabel(
                        queued ? 'queued' : 'on_its_way',
                        Boolean(i18n.language?.startsWith('zh')),
                        t
                      )}
                    </span>
                    {msg.skills?.map((name) => (
                      <span
                        key={name}
                        data-testid="composer-outbound-skill"
                        className="shrink-0 font-mono text-[11px] text-text-secondary"
                      >
                        /{name}
                      </span>
                    ))}
                    {!parsedOutbound?.hasQuotes ? (
                      <span className="min-w-0 flex-1 truncate text-[12px] text-text-primary">
                        {msg.text || (msg.skills?.length ? '' : t('workbench.composer.attachmentsOnly'))}
                      </span>
                    ) : (
                      <span className="min-w-0 flex-1 truncate text-[12px] text-text-primary">
                        {parsedOutbound.userPrompt}
                      </span>
                    )}
                    {msg.attachments ? (
                      <span className="shrink-0 text-[11px] tabular-nums text-text-muted">
                        {t('workbench.composer.outboundAttachments', { n: msg.attachments })}
                      </span>
                    ) : null}
                  </div>
                  {parsedOutbound?.hasQuotes ? (
                    <TextQuoteBlocksView parsed={parsedOutbound} />
                  ) : null}
                  <p className="text-[11px] text-text-muted">
                    {t(
                      queued
                        ? trail?.midTurn
                          ? 'workbench.composer.queuedHint'
                          : 'workbench.composer.onItsWayQueuedHint'
                        : 'workbench.composer.onItsWayHint'
                    )}
                  </p>
                  {trail ? (
                    <SendProgress trail={trail} headline={queued ? 'queued' : 'on_its_way'} />
                  ) : null}
                </div>
              );
            })}
          </div>
        ) : movedUp.length ? (
          <p
            data-testid="composer-moved-up"
            className="flex items-center gap-1.5 text-[11px] text-text-muted"
          >
            <ArrowUp size={12} className="shrink-0" />
            <span>
              {movedUp.length === 1
                ? t('workbench.composer.movedUpOne')
                : movedUp.length === 2
                  ? t('workbench.composer.movedUpBoth')
                  : t('workbench.composer.movedUpMany', { n: movedUp.length })}
            </span>
            {onShowInStream && movedTarget ? (
              <>
                <span aria-hidden>·</span>
                <button
                  type="button"
                  data-testid="composer-moved-up-show"
                  onClick={() => onShowInStream(movedTarget)}
                  className="text-text-secondary underline-offset-2 hover:text-text-primary hover:underline"
                >
                  {t('workbench.composer.show')}
                </button>
              </>
            ) : null}
          </p>
        ) : null}

        {/* 单一提示槽位（R3-C1 / P0-3）：若上方已有直发或停止错误条，严禁叠出第二条 error 态 ComposerNotice */}
        {effectiveNotice && !((error || queueError) && effectiveNotice.tone === 'error') ? (
          <p
            data-testid="composer-notice"
            data-tone={effectiveNotice.tone ?? 'plain'}
            data-readonly={readOnly ? 'true' : undefined}
            className={`flex min-w-0 items-center gap-1.5 text-[11px] ${
              effectiveNotice.tone === 'error' ? 'text-accent-error' : 'text-text-muted'
            }`}
          >
            <GitBranch size={12} className="shrink-0" />
            <span className="min-w-0 truncate" title={effectiveNotice.text}>
              {effectiveNotice.text}
            </span>
            {effectiveNotice.actionLabel ? (
              <>
                <span aria-hidden>·</span>
                <button
                  type="button"
                  data-testid="composer-notice-action"
                  disabled={!effectiveNotice.onAction}
                  onClick={effectiveNotice.onAction}
                  className="shrink-0 text-text-secondary underline-offset-2 hover:text-text-primary hover:underline disabled:cursor-default disabled:opacity-60 disabled:no-underline"
                >
                  {effectiveNotice.actionLabel}
                </button>
              </>
            ) : null}
            {effectiveNotice.onDismiss ? (
              <button
                type="button"
                data-testid="composer-notice-dismiss"
                aria-label={t('workbench.branch.dismiss')}
                title={t('workbench.branch.dismiss')}
                onClick={effectiveNotice.onDismiss}
                className="ml-auto flex h-4 w-4 shrink-0 items-center justify-center rounded-[4px] text-text-muted hover:text-text-primary"
              >
                <X size={11} />
              </button>
            ) : null}
          </p>
        ) : null}

        <CoaxialDispatchSlot
          dispatches={dispatches}
          callbackInbox={callbackInbox}
          holdingByCard={Boolean(callbackHolding || queueBlockedByCard)}
          onLocateDispatch={onLocateDispatch}
          onJumpDispatch={onJumpDispatch}
          onStopDispatch={onStopDispatch}
        />

        {interruptConfirmOpen && composerBusy && !blocked ? (
          <div
            role="alertdialog"
            data-testid="composer-interrupt-confirm"
            className="composer-interrupt-bar"
          >
            <AlertTriangle size={16} className="cib-icon" />
            <div className="cib-body">
              <div className="cib-title">
                {humanQueueItems.length > 0
                  ? t('workbench.composer.interruptConfirm.titleWithQueue', {
                      n: humanQueueItems.length,
                    })
                  : t('workbench.composer.interruptConfirm.titleEmpty')}
              </div>
              <div className="cib-sub">
                {humanQueueItems.length > 0
                  ? t('workbench.composer.interruptConfirm.subWithQueue', {
                      n: humanQueueItems.length,
                    })
                  : t('workbench.composer.interruptConfirm.subEmpty')}
              </div>
            </div>
            <div className="cib-actions">
              <button
                type="button"
                data-testid="composer-interrupt-exec"
                disabled={!hasDraft || sending}
                onClick={() => void handleExecuteInterrupt()}
                className="btn danger-exec"
              >
                {t('workbench.composer.interruptConfirm.confirmBtn')}
              </button>
              <button
                type="button"
                data-testid="composer-interrupt-cancel"
                onClick={() => setInterruptConfirmOpen(false)}
                className="cib-cancel"
              >
                {t('workbench.composer.interruptConfirm.cancelBtn')}
              </button>
            </div>
          </div>
        ) : null}

        {launchPending ? (
          <div className="cbox-launch-hint" data-testid="composer-launch-wait-hint">
            <span className="l">
              <Loader2 size={12} className="shrink-0 animate-spin text-text-muted" />
              <span>
                {armedForReady
                  ? t('workbench.launch.composerDraftReadyHint')
                  : t('workbench.launch.composerWaitHint')}
              </span>
            </span>
          </div>
        ) : null}

        <PromptComposerBox
          variant="compact"
          minLines={1}
          maxLines={9}
          hasExtraContent={attachCount > 0 || Boolean(packedBanner)}
          onExpandedChange={setIsExpanded}
          showSubmitTextInPill
          hideSubmitButton={showStopOnly}
          topEdgeOverlay={
            <LineWalker
              walking={running || sending || launchPending}
              insetClass={isExpanded ? 'inset-x-4' : 'inset-x-6'}
            />
          }
          text={text}
          onChangeText={setText}
          skills={picked}
          onAddSkill={addSkill}
          onRemoveSkill={removeSkill}
          employees={pickedEmployees}
          onAddEmployee={addEmployee}
          onRemoveEmployee={removeEmployee}
          recipes={pickedRecipes}
          onAddRecipe={addRecipe}
          onRemoveRecipe={removeRecipe}
          onOpenRecipeOverlay={onOpenRecipeOverlay}
          quotes={quotes}
          onAddQuote={addQuote}
          onUpdateQuoteNote={updateQuoteNote}
          onRemoveQuote={removeQuote}
          onClearQuotes={clearQuotes}
          focusQuoteId={focusQuoteSignal}
          onAddFiles={takeFiles}
          attachCount={attachCount}
          canSubmit={primaryCanSubmit}
          submitting={primarySubmitting}
          onSubmit={handlePrimarySubmit}
          onCancel={interruptConfirmOpen ? () => setInterruptConfirmOpen(false) : undefined}
          disabled={Boolean(blocked && !launchPending)}
          placeholder={
            launchPending
              ? t('workbench.launch.composerDraftPlaceholder')
              : blocked
                ? ''
                : composerBusy
                  ? family
                    ? t('workbench.composer.placeholderBusyWithFamily', {
                        family: familyLabel(family),
                      })
                    : t('workbench.composer.placeholderBusy')
                  : family
                    ? t('workbench.composer.placeholderWithFamily', {
                        family: familyLabel(family),
                      })
                    : t('workbench.composer.placeholder')
          }
          idPrefix="composer"
          menuPlacement="above"
          caretToRef={caretTo}
          bannerSlot={
            packedBanner ? (
              <div
                data-testid="composer-packed-bar"
                className="mb-2 flex items-center justify-between gap-2 rounded-[6px] border border-border-color bg-bg-secondary px-2.5 py-1 text-[11px] text-text-secondary"
              >
                <span className="min-w-0 truncate">
                  <strong className="font-semibold text-accent-warning">
                    {t('workbench.composer.packedBanner', { n: packedBanner.count })}
                  </strong>
                  <span className="mx-1.5 text-text-dim">·</span>
                  <code className="font-mono text-[11px] text-text-muted">
                    {packedBanner.tracePath}
                  </code>
                </span>
                <button
                  type="button"
                  data-testid="composer-packed-clear"
                  onClick={() => {
                    setPackedBanner(null);
                    setText('');
                    clearQuotes();
                  }}
                  className="shrink-0 rounded-[4px] px-1.5 py-0.5 text-[11px] text-text-muted hover:bg-bg-hover hover:text-text-primary"
                >
                  {t('workbench.composer.packedClear')}
                </button>
              </div>
            ) : null
          }
          rightActionsSlot={
            <>
              {showStackPill && stackCount > 0 && !blocked && onOpenStackSummary ? (
                <button
                  type="button"
                  data-testid="composer-stack-pill"
                  className="composer-stack-pill"
                  title={t('workbench.stack.railSummaryTitle', { count: stackCount })}
                  onClick={(e) => onOpenStackSummary(e.currentTarget)}
                >
                  <span className="csp-dot" aria-hidden="true" />
                  <span>{t('workbench.stack.title')}</span>
                  <span className="csp-cnt">{stackCount}</span>
                </button>
              ) : showStackPill && quoteCount > 0 && !blocked && onOpenStackSummary ? (
                <button
                  type="button"
                  data-testid="composer-quote-pill"
                  className="composer-stack-pill is-quote"
                  title={t('workbench.stack.summaryQuoteTitle', { count: quoteCount })}
                  onClick={(e) => onOpenStackSummary(e.currentTarget)}
                >
                  <Quote size={11} strokeWidth={2.3} className="csp-ic" aria-hidden="true" />
                  <span>{t('workbench.stack.statusQuoted')}</span>
                  <span className="csp-cnt">{quoteCount}</span>
                </button>
              ) : null}
              {showStopOnly ? (
                <button
                  type="button"
                  data-testid="composer-stop-btn"
                  disabled={stopping}
                  title={t('workbench.composer.stopTitle')}
                  aria-label={t('workbench.composer.stop')}
                  onClick={() => void handleStopRun()}
                  className="btn composer-stop"
                >
                  {stopping ? (
                    <Loader2 size={12} className="animate-spin" />
                  ) : (
                    <Square size={10} fill="currentColor" strokeWidth={0} />
                  )}
                  <span>{stopping ? t('workbench.composer.stopping') : t('workbench.composer.stop')}</span>
                </button>
              ) : composerBusy && hasDraft && !sending && !blocked ? (
                <button
                  type="button"
                  data-testid="composer-interrupt-btn"
                  aria-expanded={interruptConfirmOpen}
                  title={t('workbench.composer.interruptAndSendTitle')}
                  onClick={() => setInterruptConfirmOpen((prev) => !prev)}
                  className={`btn composer-interrupt ${interruptConfirmOpen ? 'is-armed' : ''}`}
                >
                  <Square size={10} fill="currentColor" strokeWidth={0} />
                  <span>{t('workbench.composer.interruptAndSend')}</span>
                </button>
              ) : null}
              {onBringBack && !blocked ? (
                <button
                  type="button"
                  data-testid="composer-bring-back"
                  aria-label={t('workbench.branch.bringBack')}
                  onClick={onBringBack}
                  title={t('workbench.branch.bringBackHint')}
                  className={
                    isExpanded
                      ? 'flex h-7 shrink-0 items-center gap-1.5 rounded-[8px] border border-border-accent px-3 text-[12px] text-accent-primary transition-colors hover:bg-accent-primary-10'
                      : 'flex h-[30px] w-[30px] shrink-0 items-center justify-center rounded-full border border-border-accent text-accent-primary transition-colors hover:bg-accent-primary-10'
                  }
                >
                  <CornerUpLeft size={isExpanded ? 13 : 14} strokeWidth={isExpanded ? 1.5 : 1.6} />
                  {isExpanded ? (
                    t('workbench.branch.bringBack')
                  ) : (
                    <span className="sr-only">{t('workbench.branch.bringBack')}</span>
                  )}
                </button>
              ) : null}
            </>
          }
          submitLabel={
            launchPending
              ? t('workbench.launch.composerWaitBtn')
              : composerBusy
                ? t('workbench.composer.queueNextTask')
                : t('workbench.composer.send')
          }
          submittingLabel={t('workbench.composer.sending')}
          submitAriaLabel={
            launchPending
              ? t('workbench.launch.composerWaitBtn')
              : composerBusy
                ? t('workbench.composer.queueNextTask')
                : t('workbench.composer.send')
          }
          submitTestId="composer-send"
        />
      </div>
    </div>
  );
}
