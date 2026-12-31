/**
 * RecordCard — 一条统一记录 = 一张卡片。
 *
 * 十六种形态**不是十六个平行分支**。按 spec 风险表的办法分三组，组内只换内容区：
 *
 * | 组 | 外壳 | 形态 |
 * |---|---|---|
 * | 文本类 | `TextShell` | user.say / agent.say / agent.think / context.inject |
 *
 * 文本类里 `context.inject` 走两条路：**旁路注入**（LightAgent 经 hook 塞进上下文的话，
 * `payload.source === 'hook'`）自成一色、默认摊开；其余注入照旧折叠。判据取数据层给的
 * `source`，NEVER 靠标签名反推——标签是给人看的，改一个字就会把归类改掉。
 * | 工具类 | `ToolShell` | tool.call / tool.result / subagent.dispatch / todo.snapshot / permission.outcome / media.attach |
 * | 系统类 | `SystemShell` | error / interrupt / session.state / context.compact / call.envelope / usage.tick |
 *
 * 三条硬纪律落在这个文件里：
 *
 * 1. **报错卡只显示范围、代码、消息三项，不给「查看原文」入口。** 服务端已经拦了一道
 *    （恒 403），界面这一层也不许给——两道都要有。这是安全约束不是设计选择。
 * 2. **分组编号不显示。** 那是三十几位的机器标识，对人零意义。视觉归组在
 *    `RecordStream` 里做，编号本身一个字不露。
 * 3. **不呈现任何进度。** 百分比、X 比 Y 计数、进度条、预计剩余、还没发生的步骤名，
 *    全域禁止。允许出现的量只有已发生的绝对数。
 *
 * 样式一律 Tailwind 工具类，NEVER 自定义 class name。纸面与墨色走 webUI 现有的主题
 * 变量（跟着 `[data-theme]` 走），强调色与状态色照搬工作台设计稿的色相。
 */

import { createContext, memo, useContext, useEffect, useState, type ReactNode } from 'react';
import { useTranslation } from 'react-i18next';
import {
  AlertTriangle,
  Bot,
  Braces,
  Check,
  ChevronRight,
  Circle,
  Clock,
  ExternalLink,
  FileText,
  Globe,
  Info,
  Layers,
  ListChecks,
  Lock,
  Minimize2,
  Paperclip,
  PenLine,
  Scissors,
  Search,
  ShieldAlert,
  ShieldCheck,
  Terminal,
  User,
  CornerDownRight,
  Zap,
} from 'lucide-react';
import i18n from '@/i18n';
import MarkdownContent from '@/components/ui/MarkdownContent';
import { parseCardAnswer, parseUiComponentOutput, splitTrailingBlock } from '@/utils/decisionBlock';
import {
  dedupeImageGrids,
  parseAllImageGridOutputs,
  stripImageGridBlocks,
} from '@/utils/imageGridBlock';
import { splitAttachedImages } from '@/utils/attachedImages';
import {
  dedupeAsyncCallbacks,
  splitAllLeadingBlocks,
  splitAsyncCallbackBlocks,
  type AsyncCallbackBlockItem,
} from '@/utils/asyncCallbackBlocks';
import { type EmployeeBlockItem } from '@/utils/employeeBlocks';
import { EmployeeQuotes } from './EmployeeQuote';
import EmployeeAvatar from '@/components/employees/EmployeeAvatar';
import { SkillQuotes } from './SkillQuote';
import AttachedImages from './AttachedImages';
import ImageGridCard from './ImageGridCard';
import { TextQuoteBlocksView } from './TextQuote';
import WebBridgeContextView from './WebBridgeContextView';
import { parseTextQuoteBlocks, stripTextQuoteBlocks } from '@/utils/textQuoteBlocks';
import { parseWebBridgeContext, stripWebBridgeContext } from '@/utils/webBridgeContext';
import {
  CardAnswerBody,
  CardAnswerTag,
  DecisionBroken,
  DecisionCard,
  DecisionReply,
} from './DecisionCard';
import {
  fetchWorkbenchRaw,
  queueOpOf,
  type RecordKind,
  type WorkbenchRecord,
} from '@/hooks/useWorkbenchRecords';
import {
  projectGuardBlock,
  shouldHideGuardCallArgs,
  shouldHideGuardRaw,
  type RecordGuardBlockProjection,
} from '@/ontology/runtime';

const EMPTY_HIDDEN_CALL_IDS: ReadonlySet<string> = new Set();

/**
 * Top-2 防回显上下文：承载本记录流中命中 `hide_call_args` 的安全拦截 call_id 集合，
 * 确保独立 ToolCall、ToolRunLine 与 ToolRun 折箱头在任何镜头下均物理隐藏原始命令参数。
 */
export const GuardHiddenCallIdsContext =
  createContext<ReadonlySet<string>>(EMPTY_HIDDEN_CALL_IDS);

// ── 配色 ──────────────────────────────────────────────────────────────
// **这一栏只有三个色相**：品牌绿（活跃、子轨迹）、告警橙、报错红。全部走主题变量，
// 明暗两套各取各的那一份，NEVER 写死色值。
//
// 从前这里另立了一套写死的柔色板——鼠尾草绿的「成功」、青灰的「已完成」、紫的「旁路
// 注入」。它们和主题变量各走各的，浅色主题下从来没被验过；更要紧的是，一屏记录里
// 「成功」和「已完成」占了绝大多数，给这两档各配一个颜色，等于把整条流染成彩色，
// 真正需要被一眼找到的报错反而淹在里面。
//
// 现在的规则：**默认结局不给颜色。** 成功、已完成、结束——这些是记录流的常态，用中性
// 灰。只有需要人做点什么的两档才有颜色：出错（红）、在等（橙）。
const ACCENT_TEXT = 'text-accent-primary';
const ACCENT_BG = 'bg-accent-primary-10';
const ACCENT_RING = 'ring-1 ring-border-accent';
// 人说的话：与输入框上方待发气泡同一副中性样子，不占这一屏的绿
const YOU_LABEL = 'text-[11px] font-semibold text-text-muted';
const YOU_TONE = 'bg-bg-subtle ring-1 ring-border-color';
const ERR_TEXT = 'text-accent-error';
const ERR_BG = 'bg-accent-error-10';
const ERR_RING = 'ring-1 ring-[var(--accent-error-border)]';
const WAIT_TEXT = 'text-accent-warning';
const WAIT_BG = 'bg-accent-warning-10';
const WAIT_RING = 'ring-1 ring-[var(--accent-warning-border)]';
const OK_TEXT = 'text-text-secondary';
const DONE_TEXT = 'text-text-muted';
const DONE_BG = 'bg-bg-subtle';
// 后台任务完成：不上色，卡底加一圈实线边，跟工具卡同一个形状。
const TASK_CARD_NEUTRAL = 'border border-border-color bg-bg-card';

// ── 三组归属 ──────────────────────────────────────────────────────────
export type KindGroup = 'text' | 'tool' | 'system';

/** 十六种形态各落在哪一组。测试拿它断言分组穷尽且不重叠。 */
export const KIND_GROUP: Record<RecordKind, KindGroup> = {
  'user.say': 'text',
  'agent.say': 'text',
  'agent.think': 'text',
  'context.inject': 'text',
  'tool.call': 'tool',
  'tool.result': 'tool',
  'subagent.dispatch': 'tool',
  'todo.snapshot': 'tool',
  'permission.outcome': 'tool',
  'media.attach': 'tool',
  error: 'system',
  interrupt: 'system',
  'session.state': 'system',
  'context.compact': 'system',
  'call.envelope': 'system',
  'usage.tick': 'system',
};

/**
 * 形态在界面上叫什么。这里摆的是**词表键**，NEVER 把机器标记名直接摆给人看，也 NEVER
 * 在模块级把字取出来——那会把它锁死在开局那一种语言上。取字由各张卡在渲染时做。
 */
export const KIND_LABEL_KEY: Record<RecordKind, string> = {
  'user.say': 'workbench.record.kind.userSay',
  'agent.say': 'workbench.record.kind.agentSay',
  'agent.think': 'workbench.record.kind.agentThink',
  'context.inject': 'workbench.record.kind.contextInject',
  'tool.call': 'workbench.record.kind.toolCall',
  'tool.result': 'workbench.record.kind.toolResult',
  'subagent.dispatch': 'workbench.record.kind.subagentDispatch',
  'todo.snapshot': 'workbench.record.kind.todoSnapshot',
  'permission.outcome': 'workbench.record.kind.permissionOutcome',
  'media.attach': 'workbench.record.kind.mediaAttach',
  error: 'workbench.record.kind.error',
  interrupt: 'workbench.record.kind.interrupt',
  'session.state': 'workbench.record.kind.sessionState',
  'context.compact': 'workbench.record.kind.contextCompact',
  'call.envelope': 'workbench.record.kind.callEnvelope',
  'usage.tick': 'workbench.record.kind.usageTick',
};

// ── 取值小工具 ────────────────────────────────────────────────────────
type Payload = Record<string, unknown>;

function str(payload: Payload, key: string): string {
  const value = payload[key];
  if (typeof value === 'string') return value;
  if (typeof value === 'number' || typeof value === 'boolean') return String(value);
  return '';
}

function num(payload: Payload, key: string): number | null {
  const value = payload[key];
  return typeof value === 'number' && Number.isFinite(value) ? value : null;
}

function list(payload: Payload, key: string): unknown[] {
  const value = payload[key];
  return Array.isArray(value) ? value : [];
}

function dict(value: unknown): Payload {
  return value && typeof value === 'object' && !Array.isArray(value) ? (value as Payload) : {};
}

/**
 * 毫秒 → 人话。只报已经发生的时长，NEVER 报预计还要多久。
 *
 * 取字走 i18next 实例而不是 `useTranslation`——它是纯函数，不是组件。取字发生在调用
 * 那一刻，也就是渲染那一刻，所以拿到的永远是当下这一种语言。
 */
export function formatDuration(ms: number | null): string {
  if (ms === null || ms < 0) return '';
  if (ms < 1000) return i18n.t('workbench.record.duration.ms', { n: ms });
  if (ms < 60_000) {
    return i18n.t('workbench.record.duration.sec', { n: (ms / 1000).toFixed(1) });
  }
  const minutes = Math.floor(ms / 60_000);
  const seconds = Math.round((ms % 60_000) / 1000);
  return seconds
    ? i18n.t('workbench.record.duration.minSec', { m: minutes, s: seconds })
    : i18n.t('workbench.record.duration.min', { m: minutes });
}

export function formatBytes(bytes: number | null): string {
  if (bytes === null || bytes < 0) return '';
  if (bytes < 1024) return i18n.t('workbench.record.bytes.b', { n: bytes });
  if (bytes < 1024 * 1024) {
    return i18n.t('workbench.record.bytes.kb', { n: (bytes / 1024).toFixed(1) });
  }
  return i18n.t('workbench.record.bytes.mb', { n: (bytes / 1024 / 1024).toFixed(1) });
}

/** 毫秒时间戳 → 本地日期与时刻：2026-10-31 14:50:18。naive local time，不拼 Z 后缀。 */
export function formatDateTime(ts: number): string {
  if (!ts) return '';
  const d = new Date(ts);
  const pad = (n: number) => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(
    d.getHours()
  )}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
}

/** 毫秒时间戳 → 本地时刻。naive local time，不拼 Z 后缀。 */
export function formatClock(ts: number): string {
  if (!ts) return '';
  const d = new Date(ts);
  const pad = (n: number) => String(n).padStart(2, '0');
  return `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
}

/** 单行参数预览。多行一律压成一行，长了省略——卡头不许被一条长命令顶宽。 */
export function previewArgs(args: Payload): string {
  const parts: string[] = [];
  for (const [key, value] of Object.entries(args)) {
    if (key.startsWith('__')) continue;
    const text =
      typeof value === 'string' ? value : value === null ? 'null' : JSON.stringify(value) ?? '';
    parts.push(`${key}=${text}`);
    if (parts.join(' ').length > 200) break;
  }
  return parts.join('  ').replace(/\s+/g, ' ').slice(0, 200);
}

// ── 工具家族 ──────────────────────────────────────────────────────────
const TOOL_FAMILY_LABEL_KEY: Record<string, string> = {
  shell: 'workbench.record.toolFamily.shell',
  'file-read': 'workbench.record.toolFamily.fileRead',
  'file-write': 'workbench.record.toolFamily.fileWrite',
  search: 'workbench.record.toolFamily.search',
  web: 'workbench.record.toolFamily.web',
  agent: 'workbench.record.toolFamily.agent',
  todo: 'workbench.record.toolFamily.todo',
  ask: 'workbench.record.toolFamily.ask',
  schedule: 'workbench.record.toolFamily.schedule',
  mcp: 'workbench.record.toolFamily.mcp',
  other: 'workbench.record.toolFamily.other',
};

export function toolIcon(family: string) {
  switch (family) {
    case 'shell':
      return <Terminal size={14} />;
    case 'file-read':
      return <FileText size={14} />;
    case 'file-write':
      return <PenLine size={14} />;
    case 'search':
      return <Search size={14} />;
    case 'web':
      return <Globe size={14} />;
    case 'agent':
      return <Bot size={14} />;
    case 'todo':
      return <ListChecks size={14} />;
    case 'mcp':
      return <Layers size={14} />;
    default:
      return <Braces size={14} />;
  }
}

const STATUS_TEXT_KEY: Record<string, string> = {
  ok: 'workbench.record.status.ok',
  error: 'workbench.record.status.error',
  denied: 'workbench.record.status.denied',
  interrupted: 'workbench.record.status.interrupted',
  completed: 'workbench.record.status.completed',
  pending: 'workbench.record.status.pending',
};

/** 状态一律带文字标签，颜色不是唯一通道——拿掉颜色也读得出。 */
function StatusChip({ status }: { status: string }) {
  const { t } = useTranslation();
  if (!status) return null;
  const tone =
    status === 'error'
      ? `${ERR_BG} ${ERR_TEXT}`
      : status === 'denied' || status === 'interrupted'
        ? `${WAIT_BG} ${WAIT_TEXT}`
        : `${DONE_BG} ${OK_TEXT}`;
  return (
    <span className={`rounded-full px-2 py-[1px] text-[11px] leading-[1.45] ${tone}`}>
      {STATUS_TEXT_KEY[status] ? t(STATUS_TEXT_KEY[status]) : status}
    </span>
  );
}

/** 截断三态。三者一眼可辨，且各自带图标加文字。 */
function TruncationChip({ state, ref_ }: { state: string; ref_: string }) {
  const { t } = useTranslation();
  if (state === 'clipped') {
    return (
      <span
        className={`inline-flex items-center gap-1 rounded-full px-2 py-[1px] text-[11px] ${ERR_BG} ${ERR_TEXT}`}
      >
        <Scissors size={11} />
        {t('workbench.record.clipped')}
      </span>
    );
  }
  if (state === 'offloaded') {
    return (
      <span
        className={`inline-flex max-w-full items-center gap-1 rounded-full px-2 py-[1px] text-[11px] ${DONE_BG} ${DONE_TEXT}`}
      >
        <FileText size={11} />
        <span className="truncate font-mono">
          {ref_
            ? t('workbench.record.offloadedRef', { ref: ref_ })
            : t('workbench.record.offloaded')}
        </span>
      </span>
    );
  }
  return null;
}

export interface DeliveryTriadFile {
  path: string;
  name: string;
  add: number;
  del: number;
}

export interface DeliveryTriadData {
  conclusion: string;
  files: DeliveryTriadFile[];
  verifyCommand: string;
  verifyPassed?: boolean;
}

export interface RecordStreamActions {
  onOpenFileDiff?: (filePath: string) => void;
  onPreviewFile?: (filePath: string) => void;
  onSelectSession?: (sessionId: string) => void;
}

export const RecordStreamActionsContext = createContext<RecordStreamActions>({});

// ── 三个外壳 ──────────────────────────────────────────────────────────
interface ShellProps {
  record: WorkbenchRecord;
  /** 正文可有可无：状态变更、调用边界这类形态一行就说完了，没有正文。 */
  children?: ReactNode;
}

function Timestamp({ ts }: { ts: number }) {
  const dt = formatDateTime(ts);
  if (!dt) return null;
  return <span className="shrink-0 font-mono text-[11px] text-text-muted">{dt}</span>;
}

function AgentPath({ path }: { path: string[] }) {
  const { t } = useTranslation();
  if (!path.length) return null;
  return (
    <span
      className={`inline-flex items-center gap-1 rounded-full px-2 py-[1px] text-[11px] ${ACCENT_BG} ${ACCENT_TEXT}`}
    >
      <Bot size={10} />
      {t('workbench.record.subtrace')}
    </span>
  );
}

/**
 * 每一条记录的头一行都长这样：类型标签、元信息、时刻，三样紧挨着排在左边。
 *
 * **类型靠"标签是什么样"来分，不是靠"标签写了什么"。** 十五种形态的名字都是两到四个
 * 汉字、同一个字号、同一个灰——静止时它们看上去是同一种东西，人必须逐条读字才知道
 * 这条是回复还是工具还是记账。所以标签自己带三种形状：说话的是实心字，工具的是等宽
 * 字，系统记账的是更小更淡的字。一屏扫过去，不读字也认得出哪几条是对话。
 *
 * **时刻跟在身份后面，不钉在最右。** 从前它被一段 `flex-1` 顶到栏的右边缘，一次回复
 * 循环有四五条记录，就有四五个时刻顺着右边缘往下排，彼此只差几秒，中间横着一千像素
 * 的空档——那一列既没人扫，又把每一行都拉成了跨越整栏的长条。写成"回复 模型名
 * 09:45:08"，它就只是这句话的一部分，读到哪儿看到哪儿。
 *
 * **右边缘留给结局。** 状态、截断、退出码这些"成没成"的东西才配站在右边：一栏记录
 * 扫下来，人真正顺着右边缘找的就是它们。
 */
function CardHead({
  record,
  icon,
  label,
  labelTone = 'text-text-secondary',
  meta,
  trailing,
  open,
  onToggle,
}: {
  record: WorkbenchRecord;
  icon?: ReactNode;
  label: ReactNode;
  labelTone?: string;
  meta?: ReactNode;
  trailing?: ReactNode;
  /** 给了 onToggle 才长折叠开关。 */
  open?: boolean;
  onToggle?: () => void;
}) {
  const { t } = useTranslation();
  const context = num(record.payload, 'context_tokens');
  const name = (
    <span className={`inline-flex shrink-0 items-center gap-1 ${labelTone}`}>
      {icon}
      {label}
    </span>
  );
  return (
    <header
      className="wb-record-head flex min-w-0 items-center gap-2 text-[11px] text-text-muted"
      title={
        context !== null
          ? `${t('workbench.record.usage.context')}: ${context.toLocaleString()}`
          : undefined
      }
    >
      {onToggle ? (
        <button
          type="button"
          onClick={onToggle}
          aria-expanded={open}
          className={`inline-flex shrink-0 items-center gap-1 hover:opacity-80 ${labelTone}`}
        >
          <ChevronRight
            size={12}
            className={`transition-transform duration-200 ${open ? 'rotate-90' : ''}`}
          />
          {icon}
          {label}
        </button>
      ) : (
        name
      )}
      {meta ? <span className="wb-record-head-meta">{meta}</span> : null}
      <Timestamp ts={record.ts} />
      {/* 去掉时间右侧横向分割线，仅用弹性占位把右侧结局标记推到行末 */}
      <span aria-hidden className="flex-1" />
      {trailing}
      <AgentPath path={record.agent_path} />
    </header>
  );
}

/**
 * 文本类外壳：正文优先，容器尽量轻。
 *
 * **默认没有容器。** agent 的回复是这一栏里字最多、也最该被读进去的东西；给它套一个
 * 卡底，一屏就成了五六个灰盒子叠在一起，读一段要先跨过一道边。只有需要被认出来的那
 * 几种（你说、思考、旁路）才自带纸色或虚线轮廓——由调用方经 `tone` 指定。
 *
 * **左内距与有没有纸色无关。** 从前只有带纸色的才给内距，结果一次回复循环里，带纸色
 * 的"你说"缩进十二像素，不带纸色的回复贴着栏边起字，分组头又是另一个位置——一屏下来
 * 五六个不同的左边界。眼睛每换一条记录就要重新找一次行首，读一段话的力气全花在这上
 * 面了。现在**每一条记录的字都从同一条线起**，纸色只决定它有没有底，不决定它站在哪儿。
 * 上下内距照旧只给有纸色的：没有底的那几条不需要把字撑开，撑开反而拉散了行距。
 */
export type AgentSayProgressState = 'final' | 'progress' | 'progress-live';

function TextShell({
  record,
  icon,
  label,
  labelTone,
  meta,
  trailing,
  tone = '',
  toneOpenOnly = false,
  headSpacing = false,
  spacingClass,
  sayRole,
  collapsible = false,
  defaultOpen = true,
  testId,
  children,
}: ShellProps & {
  icon?: ReactNode;
  label: string;
  labelTone?: string;
  meta?: ReactNode;
  trailing?: ReactNode;
  tone?: string;
  /**
   * 收起来时不上纸色，摊开了才上。
   *
   * 给那些**收起来只是一行、摊开才是一块内容**的形态用。一条折着的记录本来就只有一行
   * 字，给它铺一张跨满整栏的纸，纸上百分之九十是空的——「系统」那一档里这种条目占了
   * 大半，一屏下来就是十几条长灰条隔行排开，人看到的是灰条的节奏，不是那几行字写了
   * 什么。摊开之后它真的有一块内容要兜住，那时纸色才有活干。
   */
  toneOpenOnly?: boolean;
  /** 无边框回复行（如 Agent 回复）上方多留出明确留白，不靠横向分割线也能切清边界。 */
  headSpacing?: boolean;
  /** 可选覆盖上下内距类（如过程消息收紧顶距）。 */
  spacingClass?: string;
  /** 主会话 agent.say 的视觉角色（final / progress / progress-live）。 */
  sayRole?: AgentSayProgressState;
  collapsible?: boolean;
  defaultOpen?: boolean;
  testId?: string;
}) {
  const [open, setOpen] = useState(defaultOpen);
  const effectiveTone = toneOpenOnly && !open ? '' : tone;
  // 有纸色的才撑上下；左右一律给，那是全栏共用的那条起字线。
  const padded = effectiveTone && effectiveTone !== 'bg-transparent';
  const verticalSpacing =
    spacingClass ?? (padded ? 'py-2' : headSpacing ? 'pb-0.5 pt-3.5' : 'py-0.5');
  return (
    <article
      data-kind={record.kind}
      data-group={KIND_GROUP[record.kind]}
      data-say-role={sayRole}
      data-testid={testId}
      className={`min-w-0 rounded-[8px] px-3 ${verticalSpacing} ${effectiveTone}`}
    >
      <CardHead
        record={record}
        icon={icon}
        label={label}
        labelTone={labelTone}
        meta={meta}
        trailing={trailing}
        open={open}
        onToggle={collapsible ? () => setOpen((v) => !v) : undefined}
      />
      {open ? <div className="mt-1.5 min-w-0">{children}</div> : null}
    </article>
  );
}

/**
 * 工具类外壳：一行卡头（家族图标 + 名字 + 一行预览 + 状态），输出收在下面。
 *
 * **默认是收起来的。** 从前默认摊开：一次 `Read` 的输出就是两百行，一屏记录里躺着七八
 * 次调用，人要滚过几千行才看得到 agent 下一句说了什么。工具的输出是要查的时候才查的
 * 东西，卡头那一行（工具名 + 参数预览 + 状态）已经答了"它干了什么、成没成"。
 * 唯一的例外是失败：那一条自己摊开——出了错还要人再点一下才看得见，是把最该被看见的
 * 东西藏起来。
 *
 * **卡头不再自带一层底色。** 卡头有底、卡身有底、外面还有一圈边，三层套在一起，一屏
 * 就成了一堆窗口。现在整卡一个底、一圈边，卡头与卡身之间只用一条发丝线分开。
 */
function ToolShell({
  record,
  icon,
  title,
  subtitle,
  chips,
  headTone = '',
  ringTone = '',
  collapsible = false,
  defaultOpen = false,
  children,
}: ShellProps & {
  icon: ReactNode;
  title: ReactNode;
  subtitle?: ReactNode;
  chips?: ReactNode;
  headTone?: string;
  ringTone?: string;
  collapsible?: boolean;
  defaultOpen?: boolean;
}) {
  const { t } = useTranslation();
  const [open, setOpen] = useState(defaultOpen);
  const hasBody = Boolean(children);
  return (
    <article
      data-kind={record.kind}
      data-group={KIND_GROUP[record.kind]}
      className={`min-w-0 overflow-hidden rounded-[8px] border border-border-color ${
        headTone || 'bg-bg-card'
      } ${ringTone}`}
    >
      <header className="flex items-center gap-2 px-3 py-2">
        {collapsible && hasBody ? (
          <button
            type="button"
            onClick={() => setOpen((v) => !v)}
            className="shrink-0 text-text-muted hover:text-text-primary"
            aria-expanded={open}
            aria-label={t('workbench.record.toggle')}
          >
            <ChevronRight
              size={12}
              className={`transition-transform duration-200 ${open ? 'rotate-90' : ''}`}
            />
          </button>
        ) : null}
        <span className="shrink-0 text-text-muted">{icon}</span>
        {/* 工具名一律等宽字。这是"这条是工具"的第一眼线索，不必读字就成立。 */}
        <span className="shrink-0 font-mono text-[12px] font-semibold text-text-primary">
          {title}
        </span>
        {/* 时刻紧跟工具名，跟别的形态一个写法；中间那段让给参数预览，右边缘只接结局。 */}
        <Timestamp ts={record.ts} />
        <span className="min-w-0 flex-1 truncate font-mono text-[11px] text-text-muted">
          {subtitle}
        </span>
        <span className="flex shrink-0 items-center gap-1.5">
          {chips}
          <AgentPath path={record.agent_path} />
        </span>
      </header>
      {hasBody && open ? (
        <div className="min-w-0 border-t border-border-color px-3 py-2">{children}</div>
      ) : null}
    </article>
  );
}

/**
 * 系统类外壳：不是对话，是发生在会话上的事。
 *
 * **它是一行日志，不是一张卡。** 状态变更、调用边界、上下文压缩这些是引擎的记账，一场
 * 会话里能有几百条。每一条都给一个纸色方块，人读到的就是一整屏方块。所以默认无底色、
 * 11px、更淡的灰——需要它时它在，不需要时它退到背景里。
 * 只有报错与打断这两种自带纸色（由调用方经 `tone` 指定）：那两条本来就该跳出来。
 */
function SystemShell({
  record,
  icon,
  label,
  meta,
  tone = '',
  collapsible = false,
  defaultOpen = false,
  children,
}: ShellProps & {
  icon: ReactNode;
  label: ReactNode;
  meta?: ReactNode;
  tone?: string;
  collapsible?: boolean;
  defaultOpen?: boolean;
}) {
  const { t } = useTranslation();
  const [open, setOpen] = useState(defaultOpen);
  const hasBody = Boolean(children);
  const padded = Boolean(tone);
  return (
    <article
      data-kind={record.kind}
      data-group={KIND_GROUP[record.kind]}
      // 左内距跟对话卡一样，记账行的字才与上下两句发言起在同一条线上。
      className={`min-w-0 rounded-[8px] px-3 ${padded ? 'py-2' : 'py-0.5'} ${tone}`}
    >
      <div className="flex items-center gap-2 text-[11px] text-text-muted">
        {collapsible && hasBody ? (
          <button
            type="button"
            onClick={() => setOpen((v) => !v)}
            className="shrink-0 hover:text-text-primary"
            aria-expanded={open}
            aria-label={t('workbench.record.toggle')}
          >
            <ChevronRight
              size={12}
              className={`transition-transform duration-200 ${open ? 'rotate-90' : ''}`}
            />
          </button>
        ) : null}
        <span className="shrink-0">{icon}</span>
        <span className="shrink-0">{label}</span>
        {meta ? <span className="min-w-0 truncate">{meta}</span> : null}
        <Timestamp ts={record.ts} />
        <span aria-hidden className="h-px flex-1 bg-border-color" />
        <AgentPath path={record.agent_path} />
      </div>
      {hasBody && open ? <div className="mt-1.5 min-w-0">{children}</div> : null}
    </article>
  );
}

// ── 正文块 ────────────────────────────────────────────────────────────
/** 记录正文：基础阅读字号固定在 16px / 1.72，照原型。长会话一路读下来，长文行高明显省力。
    16px 是全站三档之外登记过的例外，取 `text-scaled-prose`（令牌 `--font-size-prose`），
    不手写 `text-[16px]`——手写的那一刻它又变回没人记得的隐形档位。 */
function Prose({ text }: { text: string }) {
  const { t } = useTranslation();
  if (!text) {
    return <p className="text-scaled-prose italic text-text-muted">{t('workbench.record.emptyBody')}</p>;
  }
  const parsedQuotes = parseTextQuoteBlocks(text);
  if (parsedQuotes.hasQuotes) {
    return <TextQuoteBlocksView parsed={parsedQuotes} />;
  }
  return (
    <p className="text-scaled-prose min-w-0 max-w-full whitespace-pre-wrap break-words [overflow-wrap:anywhere] leading-[1.72] text-text-primary">
      {text}
    </p>
  );
}

/**
 * 排过版的正文。agent 的回复本来就是 Markdown 写的——标题、清单、表格、代码块，
 * 照字面铺开等于把排版信息当噪音丢掉，一屏井号和星号读起来比什么都累。
 */
function Rich({
  text,
  streaming = false,
  className = '',
}: {
  text: string;
  streaming?: boolean;
  className?: string;
}) {
  const { t } = useTranslation();
  if (!text) {
    return <p className="text-scaled-prose italic text-text-muted">{t('workbench.record.emptyBody')}</p>;
  }
  const colorClass = className.includes('wb-say-progress') ? '' : 'text-text-primary';
  return (
    <MarkdownContent
      content={text}
      streaming={streaming}
      className={`text-scaled-prose min-w-0 max-w-full break-words [overflow-wrap:anywhere] leading-[1.72] ${colorClass} ${className}`.trim()}
    />
  );
}

/**
 * 等宽输出块。最高 230px，超出**在块内滚**，不撑页面。
 * 230px 约十二行，够看出这次调用干了什么，又不至于把一屏占满。
 */
function Mono({ text }: { text: string }) {
  const { t } = useTranslation();
  if (!text) {
    return <p className="text-[12px] italic text-text-muted">{t('workbench.record.noOutput')}</p>;
  }
  return (
    <pre className="max-h-[230px] min-w-0 max-w-full overflow-auto whitespace-pre-wrap break-words [overflow-wrap:anywhere] rounded-[3px] bg-bg-subtle p-2 font-mono text-[12px] leading-[1.6] text-text-secondary">
      {text}
    </pre>
  );
}

// ── 十五种形态的内容区 ────────────────────────────────────────────────
const ASYNC_CALLBACK_MODE_KEY: Record<string, string> = {
  new: 'workbench.record.asyncCallback.mode.new',
  resume: 'workbench.record.asyncCallback.mode.resume',
  send: 'workbench.record.asyncCallback.mode.send',
  invoke: 'workbench.record.asyncCallback.mode.invoke',
  ask: 'workbench.record.asyncCallback.mode.ask',
  clone: 'workbench.record.asyncCallback.mode.clone',
  clone_resume: 'workbench.record.asyncCallback.mode.cloneResume',
};

function formatCompactCwd(rawPath: string): string {
  const cleaned = rawPath.replace(/\/+$/, '');
  if (!cleaned) return '';
  const parts = cleaned.split('/').filter(Boolean);
  if (parts.length <= 2) return cleaned;
  return `…/${parts.slice(-2).join('/')}`;
}

/**
 * 下属 Worker 或同侪员工后台跑完后的异步回传卡片。
 *
 * 物理存储上它经终端 / SDK 注入父会话落为 `user.say`，但语义上它是「子任务 / 同侪协查交付报告」
 * 而非人类开口发言：
 * - 外壳走 `TASK_CARD_NEUTRAL`（完成态中性实线卡片，失败态报错红），不套「你说」气泡；
 * - 头部呈现回传角色（Worker / 同侪员工 / 同岗分身）、目标会话 / `@employeeId`、派发模式、单号与执行状态；
 * - 卡片默认折叠（收起正文与任务摘要），保持头部摘要、四态送达条与底栏入口清晰可读，点击头部可展开/收起；
 * - 展开后，多行任务书摘要默认收成单行标题预览，按需点开看完整派发诉求；
 * - 交付正文用 `<Rich>` 渲染 Markdown（标题、列表、表格、代码块），并剥掉尾部的管理者复核样板提示词。
 */
function AsyncCallbackCard({
  record,
  callback,
  dedupeCount = 1,
  employees,
  skills,
  reminders,
  queueChip,
}: {
  record: WorkbenchRecord;
  callback: AsyncCallbackBlockItem;
  dedupeCount?: number;
  employees?: EmployeeBlockItem[];
  skills?: string[];
  reminders?: string[];
  queueChip?: ReactNode;
}) {
  const { t, i18n: i18nInst } = useTranslation();
  const actions = useContext(RecordStreamActionsContext);
  const [open, setOpen] = useState(false);
  const [summaryOpen, setSummaryOpen] = useState(false);

  const isZh = i18nInst.language?.startsWith('zh');
  const isClone = callback.kind === 'clone';
  const isEmployee = callback.kind === 'employee';
  const failed = callback.status === 'failed' || (callback.exitCode !== null && callback.exitCode !== 0);
  const label = isClone
    ? t('workbench.record.asyncCallback.cloneLabel')
    : isEmployee
      ? t('workbench.record.asyncCallback.employeeLabel')
      : t('workbench.record.asyncCallback.workerLabel');
  const modeKey = ASYNC_CALLBACK_MODE_KEY[callback.mode];
  const modeLabel = modeKey
    ? t(modeKey)
    : isClone
      ? t('workbench.record.asyncCallback.mode.clone')
      : callback.mode;

  const statusObj = TASK_STATUS[failed ? 'failed' : 'completed'];
  const statusText = statusObj ? t(statusObj.key) : callback.status;
  const statusWithCode =
    failed && callback.exitCode !== null
      ? `${statusText} · ${t('workbench.record.exitCode', { code: callback.exitCode })}`
      : statusText;

  const summaryLabel = isClone
    ? t('workbench.record.asyncCallback.cloneTaskSummary')
    : isEmployee
      ? t('workbench.record.asyncCallback.originalRequest')
      : t('workbench.record.asyncCallback.taskSummary');
  const hasExpandableSummary =
    Boolean(callback.taskSummary) &&
    (callback.taskSummary.includes('\n') || callback.taskSummary.trim() !== callback.taskTitle.trim());

  const explicitStage = str(record.payload, 'async_callback_stage');
  const isQueuedPending =
    (record.kind === 'context.inject' &&
      record.payload.channel === 'queued_command' &&
      record.payload.queue_state === 'pending') ||
    (record.kind === 'session.state' && record.payload.queue_state === 'pending');
  const stage: 'delivered' | 'consumed' =
    explicitStage === 'delivered'
      ? 'delivered'
      : explicitStage === 'consumed'
        ? 'consumed'
        : isQueuedPending
          ? 'delivered'
          : 'consumed';

  const stepItems = [
    { key: 'dispatched', state: 'done', label: isZh ? '已派发' : 'Dispatched' },
    { key: 'running', state: 'done', label: isZh ? '执行中' : 'Running' },
    {
      key: 'delivered',
      state: stage === 'consumed' ? 'done' : 'now',
      label: isZh ? '已回传' : 'Delivered',
    },
    {
      key: 'consumed',
      state: stage === 'consumed' ? 'done' : 'wait',
      label: isZh ? '已入账' : 'Consumed',
    },
  ] as const;

  const cardTone = statusObj?.card ?? TASK_CARD_NEUTRAL;

  if (isClone) {
    const cloneDepth = Math.max(1, callback.cloneDepth ?? 1);
    const shortSid = callback.targetSessionId ? callback.targetSessionId.slice(0, 8) : '';
    const cloneHeadingTag = (callback.cloneLabel || '').trim() || callback.taskTitle || shortSid;
    const exitVal = callback.exitCode ?? (failed ? 1 : 0);
    const compactCwd = callback.cwd ? formatCompactCwd(callback.cwd) : '';
    const previewReportFn = actions.onPreviewFile ?? actions.onOpenFileDiff;

    return (
      <article
        data-kind={record.kind}
        data-group={KIND_GROUP[record.kind]}
        data-testid="clone-callback-card"
        data-callback-kind="clone"
        className={`cb-card is-clone min-w-0 ${cardTone}${failed ? ' is-failed' : ''}`}
      >
        <header className="cb-hd">
          <button
            type="button"
            onClick={() => setOpen((v) => !v)}
            aria-expanded={open}
            data-testid="async-callback-toggle"
            className="flex min-w-0 flex-1 items-center gap-1.5 text-left hover:opacity-80"
          >
            <span
              className={`inline-flex shrink-0 items-center gap-1 ${
                failed
                  ? `text-[11px] font-semibold ${ERR_TEXT}`
                  : 'text-[11px] font-semibold text-text-secondary'
              }`}
            >
              <ChevronRight
                size={12}
                className={`transition-transform duration-200 ${open ? 'rotate-90' : ''}`}
              />
            </span>
            <span className="cb-title">
              {callback.employeeId ? (
                <EmployeeAvatar
                  employeeId={callback.employeeId}
                  size={18}
                  testId={`cb-clone-av-${callback.employeeId}`}
                />
              ) : null}
              <span className="shrink-0">{label}</span>
              {cloneHeadingTag ? (
                <>
                  <span aria-hidden="true" className="font-normal text-text-dim">
                    ·
                  </span>
                  <span data-testid="clone-callback-label" className="min-w-0 truncate">
                    {cloneHeadingTag}
                  </span>
                </>
              ) : null}
            </span>
          </button>
          <div className="flex shrink-0 items-center gap-1.5">
            <span data-testid="clone-callback-mode" className="cb-mode-pill">
              {modeLabel}
            </span>
            <span data-testid="clone-callback-depth" className="cb-depth-pill">
              depth={cloneDepth}
            </span>
            <span
              data-testid="async-callback-exit"
              className={`cb-exit ${!failed ? 'ok-clone' : ''}`}
            >
              exit {exitVal}
            </span>
            {dedupeCount > 1 ? (
              <span data-testid="async-callback-dedupe" className="cb-dedupe">
                ×{dedupeCount} deduplicated
              </span>
            ) : null}
            {queueChip}
            <Timestamp ts={record.ts} />
            <AgentPath path={record.agent_path} />
          </div>
        </header>

        <div className="cb-steps" data-testid="async-callback-steps" data-stage={stage}>
          {stepItems.map((s, i) => (
            <span key={s.key} className="inline-flex items-center gap-1.5">
              {i > 0 ? <span className="text-text-dim">›</span> : null}
              <span className={`cb-step ${s.state}`}>
                {s.state === 'done' ? (
                  <Check size={10} />
                ) : s.state === 'now' ? (
                  <Clock size={10} />
                ) : (
                  <span aria-hidden className="inline-block h-1.5 w-1.5 rounded-full bg-current opacity-40" />
                )}
                <span>{s.label}</span>
              </span>
            </span>
          ))}
          {callback.jobId ? (
            <span
              data-testid="async-callback-job"
              className="ml-auto shrink-0 font-mono text-[10.5px] text-text-dim"
            >
              {callback.jobId}
            </span>
          ) : null}
        </div>

        {open ? (
          <div className="min-w-0">
            {callback.taskSummary || compactCwd ? (
              <div data-testid="async-callback-summary" className="cb-summary">
                {hasExpandableSummary ? (
                  <button
                    type="button"
                    onClick={() => setSummaryOpen((v) => !v)}
                    aria-expanded={summaryOpen}
                    data-testid="async-callback-summary-toggle"
                    className="cb-summary-btn"
                  >
                    <ChevronRight
                      size={11}
                      className={`shrink-0 text-text-muted transition-transform duration-200 ${
                        summaryOpen ? 'rotate-90' : ''
                      }`}
                    />
                    <span className="shrink-0 text-[11px] font-medium text-text-muted">
                      {summaryLabel}
                    </span>
                    <span className="min-w-0 flex-1 truncate text-text-secondary">
                      {callback.taskTitle}
                    </span>
                    {compactCwd ? (
                      <span
                        data-testid="clone-callback-cwd"
                        className="cb-cwd-pill"
                        title={`${t('workbench.record.asyncCallback.cloneCwdTitle')}: ${callback.cwd}`}
                      >
                        {compactCwd}
                      </span>
                    ) : null}
                  </button>
                ) : (
                  <div className="cb-summary-static">
                    <span className="shrink-0 text-[11px] font-medium text-text-muted">
                      {summaryLabel}
                    </span>
                    <span className="min-w-0 flex-1 truncate text-text-secondary">
                      {callback.taskTitle || callback.taskSummary}
                    </span>
                    {compactCwd ? (
                      <span
                        data-testid="clone-callback-cwd"
                        className="cb-cwd-pill"
                        title={`${t('workbench.record.asyncCallback.cloneCwdTitle')}: ${callback.cwd}`}
                      >
                        {compactCwd}
                      </span>
                    ) : null}
                  </div>
                )}
                {hasExpandableSummary && summaryOpen ? (
                  <div data-testid="async-callback-summary-full" className="cb-summary-full">
                    {callback.taskSummary}
                  </div>
                ) : null}
              </div>
            ) : null}

            <div
              data-testid="async-callback-body"
              className="cb-body cb-prose max-h-[230px] min-w-0 overflow-auto"
            >
              <Rich text={callback.resultBody} />
            </div>

            {callback.batchNotice ? (
              <div
                data-testid="async-callback-batch-notice"
                className="border-t border-border-color px-[14px] py-1.5 text-[11px] text-text-muted"
              >
                {callback.batchNotice}
              </div>
            ) : null}

            {reminders?.length ? (
              <div className="px-[14px] pb-2">
                <Reminders items={reminders} record={record} />
              </div>
            ) : null}
          </div>
        ) : null}

        {callback.targetSessionId || callback.reportFile ? (
          <div className="cb-foot" data-testid="async-callback-foot">
            <span className="min-w-0 truncate">
              {t('workbench.record.asyncCallback.cloneFootPrefix')} ·{' '}
              <code className="font-mono text-text-secondary" title={callback.targetSessionId}>
                {shortSid || callback.targetSessionId}
              </code>
              {callback.employeeId
                ? ` · @${callback.employeeId}（${t('workbench.record.asyncCallback.cloneLedgerNote')}）`
                : ''}
            </span>
            <span className="cb-foot-acts">
              {callback.reportFile && previewReportFn ? (
                <button
                  type="button"
                  data-testid="clone-cb-report-btn"
                  onClick={() => previewReportFn(callback.reportFile!)}
                  className="inline-flex h-[22px] shrink-0 items-center gap-1 rounded-[5px] border border-border-color bg-bg-card px-2 text-[11px] text-text-secondary hover:bg-bg-hover hover:text-text-primary"
                >
                  <FileText size={11} />
                  <span>{t('workbench.record.asyncCallback.previewReport')}</span>
                </button>
              ) : null}
              {callback.targetSessionId && actions.onSelectSession ? (
                <button
                  type="button"
                  data-testid="clone-cb-open-btn"
                  onClick={() => actions.onSelectSession?.(callback.targetSessionId)}
                  className="inline-flex h-[22px] shrink-0 items-center gap-1 rounded-[5px] border border-border-color bg-bg-card px-2 text-[11px] text-text-secondary hover:bg-bg-hover hover:text-text-primary"
                >
                  <span>{t('workbench.record.asyncCallback.openCloneSession')}</span>
                  <ExternalLink size={11} />
                </button>
              ) : null}
            </span>
          </div>
        ) : null}
      </article>
    );
  }

  return (
    <article
      data-kind={record.kind}
      data-group={KIND_GROUP[record.kind]}
      data-testid="async-callback-card"
      className={`cb-card min-w-0 ${cardTone}${failed ? ' is-failed' : ''}`}
    >
      <header className="cb-hd">
        <button
          type="button"
          onClick={() => setOpen((v) => !v)}
          aria-expanded={open}
          data-testid="async-callback-toggle"
          className="flex min-w-0 flex-1 items-center gap-1.5 text-left hover:opacity-80"
        >
          <span
            className={`inline-flex shrink-0 items-center gap-1 ${
              failed
                ? `text-[11px] font-semibold ${ERR_TEXT}`
                : 'text-[11px] font-semibold text-text-secondary'
            }`}
          >
            <ChevronRight
              size={12}
              className={`transition-transform duration-200 ${open ? 'rotate-90' : ''}`}
            />
            <Bot size={12} />
          </span>
          <span className="cb-title">
            <span className="shrink-0">{label}</span>
            {callback.employeeId ? (
              <span
                data-testid="async-callback-employee"
                className="shrink-0 font-mono text-[11px] text-text-primary"
              >
                @{callback.employeeId}
              </span>
            ) : null}
            {callback.targetSessionId ? (
              <span
                data-testid="async-callback-session"
                className="max-w-[170px] truncate font-mono text-[11px] font-normal text-text-muted"
                title={callback.targetSessionId}
              >
                {callback.targetSessionId}
              </span>
            ) : null}
            {modeLabel ? (
              <span className="shrink-0 text-[11px] font-normal text-text-muted">· {modeLabel}</span>
            ) : null}
            {callback.agentKernel ? (
              <span className="shrink-0 truncate font-mono text-[11px] font-normal text-text-dim">
                · {callback.agentKernel}
              </span>
            ) : null}
          </span>
        </button>
        <div className="flex shrink-0 items-center gap-1.5">
          {dedupeCount > 1 ? (
            <span data-testid="async-callback-dedupe" className="cb-dedupe">
              ×{dedupeCount} deduplicated
            </span>
          ) : null}
          {failed && callback.exitCode !== null ? (
            <span
              data-testid="async-callback-exit"
              className="cb-exit"
            >
              exit {callback.exitCode}
            </span>
          ) : null}
          {statusObj ? (
            <span
              data-testid="async-callback-status"
              className={`shrink-0 rounded-full px-2 py-[1px] text-[11px] font-medium ${statusObj.tone}`}
            >
              {statusWithCode}
            </span>
          ) : null}
          {queueChip}
          <Timestamp ts={record.ts} />
          <AgentPath path={record.agent_path} />
        </div>
      </header>

      <div className="cb-steps" data-testid="async-callback-steps" data-stage={stage}>
        {stepItems.map((s, i) => (
          <span key={s.key} className="inline-flex items-center gap-1.5">
            {i > 0 ? <span className="text-text-dim">›</span> : null}
            <span className={`cb-step ${s.state}`}>
              {s.state === 'done' ? (
                <Check size={10} />
              ) : s.state === 'now' ? (
                <Clock size={10} />
              ) : (
                <span aria-hidden className="inline-block h-1.5 w-1.5 rounded-full bg-current opacity-40" />
              )}
              <span>{s.label}</span>
            </span>
          </span>
        ))}
        {callback.jobId ? (
          <span
            data-testid="async-callback-job"
            className="ml-auto shrink-0 font-mono text-[10.5px] text-text-dim"
          >
            {callback.jobId}
          </span>
        ) : null}
      </div>

      {open ? (
        <div className="min-w-0">
          {employees?.length ? (
            <div className="px-[14px] pt-2">
              <EmployeeQuotes employees={employees} />
            </div>
          ) : null}
          {skills?.length ? (
            <div className="px-[14px] pt-2">
              <SkillQuotes names={skills} />
            </div>
          ) : null}
          {callback.taskSummary ? (
            <div data-testid="async-callback-summary" className="cb-summary">
              {hasExpandableSummary ? (
                <button
                  type="button"
                  onClick={() => setSummaryOpen((v) => !v)}
                  aria-expanded={summaryOpen}
                  data-testid="async-callback-summary-toggle"
                  className="cb-summary-btn"
                >
                  <ChevronRight
                    size={11}
                    className={`shrink-0 text-text-muted transition-transform duration-200 ${
                      summaryOpen ? 'rotate-90' : ''
                    }`}
                  />
                  <span className="shrink-0 text-[11px] font-medium text-text-muted">{summaryLabel}</span>
                  <span className="min-w-0 flex-1 truncate text-text-secondary">{callback.taskTitle}</span>
                </button>
              ) : (
                <div className="cb-summary-static">
                  <span className="shrink-0 text-[11px] font-medium text-text-muted">{summaryLabel}</span>
                  <span className="min-w-0 flex-1 truncate text-text-secondary">
                    {callback.taskTitle || callback.taskSummary}
                  </span>
                </div>
              )}
              {hasExpandableSummary && summaryOpen ? (
                <div
                  data-testid="async-callback-summary-full"
                  className="cb-summary-full"
                >
                  {callback.taskSummary}
                </div>
              ) : null}
            </div>
          ) : null}
          <div
            data-testid="async-callback-body"
            className="cb-body cb-prose max-h-[230px] min-w-0 overflow-auto"
          >
            <Rich text={callback.resultBody} />
          </div>
          {callback.batchNotice ? (
            <div
              data-testid="async-callback-batch-notice"
              className="border-t border-border-color px-[14px] py-1.5 text-[11px] text-text-muted"
            >
              {callback.batchNotice}
            </div>
          ) : null}
          {reminders?.length ? (
            <div className="px-[14px] pb-2">
              <Reminders items={reminders} record={record} />
            </div>
          ) : null}
        </div>
      ) : null}

      {callback.targetSessionId ? (
        <div className="cb-foot" data-testid="async-callback-foot">
          <span className="min-w-0 truncate">
            {isZh ? '来源会话 · ' : 'Source · '}
            <code className="font-mono text-text-secondary">{callback.targetSessionId}</code>
          </span>
          {actions.onSelectSession ? (
            <button
              type="button"
              data-testid="async-callback-jump"
              onClick={() => actions.onSelectSession?.(callback.targetSessionId)}
              className="inline-flex h-[22px] shrink-0 items-center gap-1 rounded-[5px] border border-border-color bg-bg-card px-2 text-[11px] text-text-secondary hover:bg-bg-hover hover:text-text-primary"
            >
              <span>{isZh ? '打开来源会话' : 'Open source'}</span>
              <ExternalLink size={11} />
            </button>
          ) : null}
        </div>
      ) : null}
    </article>
  );
}

function AsyncCallbackCards({
  record,
  callbacks,
  employees,
  skills,
  reminders,
  queueChip,
}: {
  record: WorkbenchRecord;
  callbacks: AsyncCallbackBlockItem[];
  employees?: EmployeeBlockItem[];
  skills?: string[];
  reminders?: string[];
  queueChip?: ReactNode;
}) {
  const deduped = dedupeAsyncCallbacks(callbacks);
  const streamDedupe = num(record.payload, 'async_callback_dedupe');
  const streamExtra = streamDedupe !== null && streamDedupe > 1 ? streamDedupe - 1 : 0;

  if (deduped.length === 1) {
    const item = deduped[0];
    return (
      <AsyncCallbackCard
        record={record}
        callback={item.callback}
        dedupeCount={item.dedupeCount + streamExtra}
        employees={employees}
        skills={skills}
        reminders={reminders}
        queueChip={queueChip}
      />
    );
  }
  return (
    <div className="min-w-0 space-y-2">
      {deduped.map((item, idx) => (
        <AsyncCallbackCard
          key={item.callback.jobId || idx}
          record={record}
          callback={item.callback}
          dedupeCount={idx === deduped.length - 1 ? item.dedupeCount + streamExtra : item.dedupeCount}
          employees={idx === 0 ? employees : undefined}
          skills={idx === 0 ? skills : undefined}
          reminders={idx === deduped.length - 1 ? reminders : undefined}
          queueChip={idx === 0 ? queueChip : undefined}
        />
      ))}
    </div>
  );
}

/**
 * 你说的那句话。
 *
 * **人的输入要一眼认得出来。** 一场会话里人真正开口的次数是个位数，其余全是 agent、
 * 工具与旁路在说话；这几张卡要是跟周围一个颜色，人就得逐张读标签才能找到"我当时问的
 * 是什么"。所以整卡换纸色加一圈环——不用单边竖条，那是肌肉记忆不是设计。
 */
function UserSay({ record }: { record: WorkbenchRecord }) {
  const { t } = useTranslation();
  const voice = useContext(RecordVoiceContext);
  const p = record.payload;
  const images = list(p, 'images');
  const mode = str(p, 'input_mode');
  const command = str(p, 'command');
  const reminders = list(p, 'reminders').filter((r): r is string => typeof r === 'string' && !!r);
  // 会话页点名的员工语境、skill 与后台异步回传块嵌在正文前面，各自拆成独立卡片；发的图以路径
  // 拼在正文尾巴上，摘出来摆成缩略图。正文只留人写的话。
  const { text: afterBlocks, employees, skills, callbacks } = splitAllLeadingBlocks(str(p, 'text'));
  const { text, images: attached } = splitAttachedImages(afterBlocks);

  const hasHumanContent = Boolean(
    text.trim() || command || images.length || attached.length
  );

  if (callbacks.length > 0 && !hasHumanContent) {
    return (
      <AsyncCallbackCards
        record={record}
        callbacks={callbacks}
        employees={employees}
        skills={skills}
        reminders={reminders}
      />
    );
  }

  // 敲在输入框里是常态，说出来等于没说。只有"当时不是直接打字"才值得标一句：插话是
  // 趁 agent 在忙时打进去的，接口发起的那几条根本不是人坐在这儿敲的。
  const modeKey = INPUT_MODE_LABEL_KEY[mode];
  const inline = !!command && isInlineArg(text);
  const cardAnswer = command ? null : parseCardAnswer(text);
  const bridge = command || cardAnswer ? null : parseWebBridgeContext(text);
  const proseText = bridge?.hasBridgeContext ? bridge.userPrompt : text;

  const userShell = (
    <TextShell
      record={record}
      icon={command ? <Terminal size={12} /> : <User size={12} />}
      label={voice?.user ?? t(KIND_LABEL_KEY['user.say'])}
      labelTone={YOU_LABEL}
      tone={YOU_TONE}
      meta={cardAnswer ? <CardAnswerTag /> : modeKey ? t(modeKey) : undefined}
    >
      <EmployeeQuotes employees={employees} />
      <SkillQuotes names={skills} />
      {/* 命令摆成一枚等宽徽标。参数跟不跟它连排，看参数是**一个取值**还是**一段话**：
          `/model Opus` 人打的就是连着的一句，拆成两行两种字号会读成"命令是 /model，
          然后我说了一句 Opus"；`/goal` 后面那一整段任务书（本机最长 2601 字、82 条带
          换行）挤进徽标里则谁都读不下去。判据取形状不取语义——单行且短的连排，带换行
          或长的分开。 */}
      {command ? (
        <p
          data-testid="user-command"
          className="inline-block max-w-full whitespace-pre-wrap break-words [overflow-wrap:anywhere] rounded-[4px] bg-bg-card px-2 py-[3px] font-mono text-[12px] text-text-primary"
        >
          {inline ? `${command} ${text}` : command}
        </p>
      ) : null}
      {!inline &&
      (proseText || bridge?.hasBridgeContext || (!command && !skills.length && !employees.length)) ? (
        <div className={command ? 'mt-1.5' : undefined}>
          {cardAnswer ? (
            <CardAnswerBody answer={cardAnswer} />
          ) : (
            <>
              {proseText || (!bridge?.hasBridgeContext && !command && !skills.length && !employees.length) ? (
                <Prose text={proseText} />
              ) : null}
              {bridge?.hasBridgeContext ? <WebBridgeContextView parsed={bridge} /> : null}
            </>
          )}
        </div>
      ) : null}
      {images.length ? (
        <p className="mt-1.5 text-[11px] text-text-muted">
          {t('workbench.record.attachedImages', { n: images.length })}
        </p>
      ) : null}
      <AttachedImages images={attached} />
      {reminders.length ? <Reminders items={reminders} record={record} /> : null}
    </TextShell>
  );

  if (callbacks.length > 0) {
    return (
      <div className="min-w-0 space-y-2">
        <div data-minimap-part="agent" className="min-w-0">
          <AsyncCallbackCards record={record} callbacks={callbacks} />
        </div>
        <div data-minimap-part="user" className="min-w-0">
          {userShell}
        </div>
      </div>
    );
  }

  return userShell;
}

/**
 * 这段参数该不该跟命令连成一句。
 *
 * 分界不在语义上——界面看不出 `Opus` 是取值而 `修完 bug` 是句子，也不需要看出来：
 * **短到一行读得完的，连排都不难看**。本机 343 条斜杠命令里 21 条参数在这个范围内
 * （`/model Opus`、`/effort low` 是主力），其余不是空的，就是 `/goal` 后面那种整段
 * 任务书——42 条二十到六十字的指令句、132 条六十字以上、其中 82 条带换行。
 *
 * 二十四这个数是照真实数据划的，不是猜的：短参数那一批最长七个字，指令句那一批最短
 * 二十二字，界线落在两批中间的空当里，两边都不贴边。
 */
const INLINE_ARG_MAX = 24;

function isInlineArg(text: string): boolean {
  return !!text && !text.includes('\n') && text.length <= INLINE_ARG_MAX;
}

/**
 * 当时这句话是怎么进来的。**打字是常态，不标**——每张卡都挂一句"输入方式 typed"，
 * 等于把机器字段名摆给人看，还把真正特殊的那两种淹掉了。
 */
const INPUT_MODE_LABEL_KEY: Record<string, string> = {
  queued: 'workbench.record.inputMode.queued',
  sdk: 'workbench.record.inputMode.sdk',
  suggestion_accepted: 'workbench.record.inputMode.suggestion',
  'slash-command': 'workbench.record.inputMode.slashCommand',
  'bash-command': 'workbench.record.inputMode.bashCommand',
};

/**
 * 引擎追加在这句话尾巴上的提醒。
 *
 * 它跟人写的那段话之间在档案里没有任何分隔，照原样铺开会读成人自己说的——那些"记得
 * 用 uv run"之类的句子，人从来没打过。所以剥出来折起来，要看再点开。
 */
function Reminders({ items, record }: { items: string[]; record?: WorkbenchRecord }) {
  const { t } = useTranslation();
  const [open, setOpen] = useState(false);
  return (
    <div className="mt-2">
      <button
        type="button"
        onClick={() => setOpen((v) => !v)}
        aria-expanded={open}
        data-testid="user-reminders"
        className="inline-flex items-center gap-1 text-[11px] text-text-muted hover:text-text-secondary"
      >
        <ChevronRight
          size={11}
          className={`transition-transform duration-200 ${open ? 'rotate-90' : ''}`}
        />
        {t('workbench.record.appendedReminders', { n: items.length })}
      </button>
      {open ? (
        <div className="mt-1.5 space-y-1.5">
          {items.map((text, i) => {
            const parsed = splitAsyncCallbackBlocks(text);
            if (parsed.callbacks.length > 0 && record) {
              return (
                <div key={i} className="min-w-0 space-y-1.5">
                  <AsyncCallbackCards record={record} callbacks={parsed.callbacks} />
                  {parsed.text.trim() ? (
                    <div className="max-h-[200px] min-w-0 max-w-full overflow-auto whitespace-pre-wrap break-words [overflow-wrap:anywhere] rounded-[6px] border border-dashed border-border-color px-2.5 py-1.5 text-[12px] leading-[1.7] text-text-muted">
                      {parsed.text}
                    </div>
                  ) : null}
                </div>
              );
            }
            return (
              <div
                key={i}
                className="max-h-[200px] min-w-0 max-w-full overflow-auto whitespace-pre-wrap break-words [overflow-wrap:anywhere] rounded-[6px] border border-dashed border-border-color px-2.5 py-1.5 text-[12px] leading-[1.7] text-text-muted"
              >
                {text}
              </div>
            );
          })}
        </div>
      ) : null}
    </div>
  );
}

function parseDeliveryTriad(raw: unknown): DeliveryTriadData | null {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return null;
  const obj = raw as Record<string, unknown>;
  const conclusion = typeof obj.conclusion === 'string' ? obj.conclusion.trim() : '';
  const verifyCommand = typeof obj.verifyCommand === 'string' ? obj.verifyCommand.trim() : '';
  const rawFiles = Array.isArray(obj.files) ? obj.files : [];
  const files: DeliveryTriadFile[] = [];
  for (const item of rawFiles) {
    if (!item || typeof item !== 'object' || Array.isArray(item)) continue;
    const f = item as Record<string, unknown>;
    const path = typeof f.path === 'string' ? f.path : '';
    const name = typeof f.name === 'string' ? f.name : path.split('/').pop() || path;
    if (!path && !name) continue;
    files.push({
      path: path || name,
      name,
      add: typeof f.add === 'number' && Number.isFinite(f.add) ? f.add : 0,
      del: typeof f.del === 'number' && Number.isFinite(f.del) ? f.del : 0,
    });
  }
  if (!conclusion && !files.length && !verifyCommand) return null;
  return {
    conclusion,
    files,
    verifyCommand,
    verifyPassed: obj.verifyPassed !== false,
  };
}

function DeliveryTriad({ data }: { data: DeliveryTriadData }) {
  const { i18n: i18nInst } = useTranslation();
  const actions = useContext(RecordStreamActionsContext);
  const isZh = i18nInst.language?.startsWith('zh');
  const statusText =
    data.verifyPassed !== false ? (isZh ? '已验证' : 'Verified') : isZh ? '未通过' : 'Unverified';
  const verifyLabel = data.verifyCommand ? `${statusText} · ${data.verifyCommand}` : statusText;
  return (
    <section className="delivery-triad" data-testid="delivery-triad">
      <span
        className="dt-verify-badge"
        data-testid="delivery-triad-verify"
        title={data.verifyCommand || undefined}
      >
        <Check size={12} />
        <span className="truncate">{verifyLabel}</span>
      </span>
      {data.files.length > 0 ? (
        <div className="dt-files">
          {data.files.map((f) => (
            <button
              key={f.path}
              type="button"
              data-testid="delivery-triad-file"
              onClick={() => actions.onOpenFileDiff?.(f.path)}
              className="dt-diff-pill"
              title={f.path}
            >
              <span>{f.name}</span>
              {f.add > 0 ? <span className="add">+{f.add}</span> : null}
              {f.del > 0 ? <span className="del">-{f.del}</span> : null}
            </button>
          ))}
        </div>
      ) : null}
    </section>
  );
}

interface RectifyMeta {
  badge: string;
  rawText: string;
  rawHead: string;
}

function parseRectifyMeta(raw: unknown): RectifyMeta | null {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return null;
  const obj = raw as Record<string, unknown>;
  const badge = typeof obj.badge === 'string' ? obj.badge.trim() : '';
  const rawText =
    typeof obj.raw_text === 'string'
      ? obj.raw_text
      : typeof obj.rawText === 'string'
        ? obj.rawText
        : '';
  const rawHead =
    typeof obj.raw_head === 'string'
      ? obj.raw_head.trim()
      : typeof obj.rawHead === 'string'
        ? obj.rawHead.trim()
        : '';
  if (!badge && !rawText) return null;
  return { badge, rawText, rawHead };
}

/**
 * Stop 守卫纠偏提示条（1:1 对齐主原型 `#sessions/card-rectify-single-choice`）。
 * 克制中性徽标 + 可折叠拦截原文抽屉，无侵入地呈现后台自动纠偏链路。
 */
function RectifyStrip({ meta }: { meta: RectifyMeta }) {
  const { t } = useTranslation();
  const [rawOpen, setRawOpen] = useState(false);
  return (
    <div className="my-2 flex flex-col gap-1.5" data-testid="rectify-strip">
      <div className="flex flex-wrap items-center gap-2">
        <span
          data-testid="rectify-badge"
          className="inline-flex min-h-6 items-center gap-1.5 rounded-[6px] border border-border-color bg-bg-secondary px-[9px] py-[2px] text-[11px] font-medium text-text-secondary"
        >
          <ShieldCheck size={12} className="shrink-0 text-accent-primary" />
          <span>{meta.badge || t('workbench.record.rectifyBadge')}</span>
        </span>
        {meta.rawText ? (
          <button
            type="button"
            data-testid="rectify-toggle-raw"
            aria-expanded={rawOpen}
            onClick={() => setRawOpen((v) => !v)}
            className="rounded-[4px] px-[5px] py-[2px] text-[11px] text-text-muted underline underline-offset-[3px] hover:bg-bg-hover hover:text-text-primary"
          >
            {rawOpen ? t('workbench.record.rectifyHideRaw') : t('workbench.record.rectifyViewRaw')}
          </button>
        ) : null}
      </div>
      {rawOpen && meta.rawText ? (
        <div
          data-testid="rectify-raw-drawer"
          className="rounded-[8px] border border-border-color bg-bg-secondary px-[11px] py-[9px] text-[12px] leading-[1.55] text-text-secondary"
        >
          <div className="mb-1 text-[11px] font-semibold text-text-muted">
            {meta.rawHead || t('workbench.record.rectifyRawHead')}
          </div>
          <pre className="m-0 whitespace-pre-wrap break-words font-mono text-[11px] text-text-secondary">
            {meta.rawText}
          </pre>
        </div>
      ) : null}
    </div>
  );
}

/**
 * agent 的回复。末尾是 `answer-needed-by-human` 区块的，正文照常、区块换成决定卡片。
 *
 * 只认主会话的回复：子 agent 问的是主控，主控看的是 tmux 会话、看不到页面上的卡片，
 * 画成可点的卡只会让人替主控作答。子 agent 那一块照普通代码块显示。
 */
function AgentSay({
  record,
  streaming = false,
  progressState,
}: {
  record: WorkbenchRecord;
  streaming?: boolean;
  progressState?: AgentSayProgressState;
}) {
  const { t } = useTranslation();
  const voice = useContext(RecordVoiceContext);
  const p = record.payload;
  const text = str(p, 'text');
  const delegatedUi = str(p, 'ui_component');
  const suppressed = p.ui_component_delegated === true;
  const delegatedGridBodies = list(p, 'ui_image_grids').filter(
    (v): v is string => typeof v === 'string' && !!v
  );
  const delegatedGrids = !record.agent_path.length
    ? delegatedGridBodies.flatMap((raw) => parseAllImageGridOutputs(raw))
    : [];
  const imageGrids = !record.agent_path.length
    ? dedupeImageGrids(
        delegatedGrids.length > 0 ? delegatedGrids : parseAllImageGridOutputs(text)
      )
    : [];
  const bodyWithoutGrid =
    !record.agent_path.length && imageGrids.length > 0 ? stripImageGridBlocks(text) : text;
  const rawTrailing = record.agent_path.length ? null : splitTrailingBlock(bodyWithoutGrid);
  const uiFromDelegated =
    !suppressed && !record.agent_path.length && delegatedUi
      ? parseUiComponentOutput(delegatedUi, true)
      : null;
  const trailing = suppressed || (uiFromDelegated && uiFromDelegated.ok) ? null : rawTrailing;
  const displayText = rawTrailing && !trailing ? rawTrailing.body : bodyWithoutGrid;
  const uiComponent =
    !trailing && !suppressed && !record.agent_path.length
      ? uiFromDelegated ?? parseUiComponentOutput(bodyWithoutGrid)
      : null;
  const brokenRaw =
    uiComponent && !uiComponent.ok
      ? delegatedUi || (!bodyWithoutGrid.includes('```') ? bodyWithoutGrid : '')
      : '';
  const deliveryTriad = !record.agent_path.length
    ? parseDeliveryTriad(p.delivery_triad)
    : null;
  const rectifyMeta = !record.agent_path.length ? parseRectifyMeta(p.rectify) : null;
  const isMainAgentSay = record.agent_path.length === 0;
  const effectiveState: AgentSayProgressState | undefined = isMainAgentSay
    ? progressState ?? 'final'
    : undefined;
  const isProgress = effectiveState === 'progress';
  const isProgressLive = effectiveState === 'progress-live';
  const bodyClassName = isProgress
    ? 'wb-say-progress'
    : isProgressLive
      ? 'wb-say-progress-live'
      : '';
  const headIcon = isProgress ? (
    <span
      aria-hidden="true"
      className="inline-block h-[5px] w-[5px] shrink-0 rounded-full bg-[var(--text-dim)]"
    />
  ) : isProgressLive ? (
    <span
      aria-hidden="true"
      className="inline-block h-[6px] w-[6px] shrink-0 rounded-full bg-[var(--accent-primary)] animate-pulse"
    />
  ) : (
    <Bot size={12} />
  );
  const headLabel = isProgress
    ? t('workbench.record.kind.agentProgress')
    : isProgressLive
      ? t('workbench.record.kind.agentProgressLive')
      : voice?.agent ?? t(KIND_LABEL_KEY['agent.say']);
  const headLabelTone = isProgress
    ? 'text-[11px] font-normal text-text-muted'
    : isProgressLive
      ? 'text-[11.5px] font-medium text-text-secondary'
      : 'text-[12px] font-medium text-text-secondary';
  const spacingClass = isProgress
    ? 'pb-0.5 pt-1.5'
    : isProgressLive
      ? 'pb-0.5 pt-2'
      : 'pb-0.5 pt-3.5';
  return (
    <TextShell
      record={record}
      icon={headIcon}
      label={headLabel}
      /* 署名不该跟它署的那段话一样黑。正文就在下一行、13px、最深的墨色；头上再压一行
         同色的粗字，两个都想当主角，读到的人先看到的是"回复"两个字而不是回复本身。
         降到次级墨色加中等字重——认得出是发言（实心字），但不跟正文抢。
         模型名不在这里写：每一轮都重写一遍同一个牌子，一场会话几百轮就是几百遍；
         名字常驻在输入框右下那边，一次性说清"现在是谁在答"。 */
      labelTone={headLabelTone}
      tone="bg-transparent"
      headSpacing
      spacingClass={spacingClass}
      sayRole={effectiveState}
    >
      {trailing ? (
        <>
          {rectifyMeta ? (
            <>
              <Rich text={trailing.body} streaming={streaming} className={bodyClassName} />
              <RectifyStrip meta={rectifyMeta} />
              <DecisionReply
                recordId={record.id}
                recordSessionId={record.session_id}
                text={bodyWithoutGrid}
                split={{ ...trailing, body: '' }}
                rich={(s) => <Rich text={s} streaming={streaming} className={bodyClassName} />}
              />
            </>
          ) : (
            <DecisionReply
              recordId={record.id}
              recordSessionId={record.session_id}
              text={bodyWithoutGrid}
              split={trailing}
              rich={(s) => <Rich text={s} streaming={streaming} className={bodyClassName} />}
            />
          )}
          {deliveryTriad ? <DeliveryTriad data={deliveryTriad} /> : null}
          {imageGrids.map((grid, idx) => (
            <ImageGridCard key={`grid-${idx}`} block={grid} />
          ))}
        </>
      ) : (
        <>
          <Rich text={displayText} streaming={streaming} className={bodyClassName} />
          {deliveryTriad ? <DeliveryTriad data={deliveryTriad} /> : null}
          {imageGrids.map((grid, idx) => (
            <ImageGridCard key={`grid-${idx}`} block={grid} />
          ))}
          {rectifyMeta ? <RectifyStrip meta={rectifyMeta} /> : null}
          {uiComponent ? (
            uiComponent.ok ? (
              <DecisionCard
                block={uiComponent.block}
                recordId={record.id}
                recordSessionId={record.session_id}
                reveal={p.ui_component_reveal === true}
              />
            ) : (
              <DecisionBroken
                raw={brokenRaw}
                reason={uiComponent.reason}
                rich={(s) => <Rich text={s} />}
              />
            )
          ) : null}
        </>
      )}
    </TextShell>
  );
}

/**
 * agent 想了一轮。空思考静默隐藏；非空时默认折叠为单行摘要 `.fold-think`，点击展开 `.fold-think-body`。
 */
function AgentThink({ record }: { record: WorkbenchRecord }) {
  const { t } = useTranslation();
  const text = (str(record.payload, 'text') || str(record.payload, 'thinking')).trim();
  const [open, setOpen] = useState(false);
  if (!text) return null;
  const clock = formatClock(record.ts);
  return (
    <div
      data-kind={record.kind}
      data-group="text"
      data-testid="think-line"
      className="fold-think min-w-0"
    >
      <button
        type="button"
        onClick={() => setOpen((v) => !v)}
        aria-expanded={open}
        aria-label={t('workbench.record.toggle')}
        className="fold-think-hd"
      >
        <ChevronRight
          size={12}
          className={`shrink-0 transition-transform duration-200 ${open ? 'rotate-90' : ''}`}
        />
        <span className="tag">{t(KIND_LABEL_KEY['agent.think'])}</span>
        <span className="txt truncate">{text}</span>
        {clock ? <span className="tm">{clock}</span> : null}
      </button>
      {open ? <div className="fold-think-body">{text}</div> : null}
    </div>
  );
}

/**
 * hook 是在什么当口把话塞进来的。取中文，NEVER 把 ``PreToolUse`` 这种机器名摆给人看
 * ——认不出这几个词的人，看到它只知道"有东西"，看不出"有东西拦在我动手之前"。
 */
const HOOK_EVENT_LABEL_KEY: Record<string, string> = {
  SessionStart: 'workbench.record.hookEvent.SessionStart',
  UserPromptSubmit: 'workbench.record.hookEvent.UserPromptSubmit',
  PreToolUse: 'workbench.record.hookEvent.PreToolUse',
  PostToolUse: 'workbench.record.hookEvent.PostToolUse',
  Stop: 'workbench.record.hookEvent.Stop',
  PreCompact: 'workbench.record.hookEvent.PreCompact',
  Notification: 'workbench.record.hookEvent.Notification',
};

/**
 * 旁路注入卡：**不是人说的，也不是 agent 说的，是第三方塞进这场对话的话。**
 *
 * 这一格从前混在通用的「注入内容」里、默认折叠、标签是 `PreToolUse:Bash` 这种机器串，
 * 结果是整条旁路在中栏上等于不存在。现在它自成一色、默认摊开、按事件说人话，并且**同
 * 一次注入只出一张卡**（hook 进程的原始标准输出那一份在数据层就并掉了）。
 *
 * 一次事件上挂了几个 hook 就有几段，段界保留——两个 hook 各说一句，和一个 hook 说了
 * 很长一句，读起来是两回事。
 */
function HookInject({ record }: { record: WorkbenchRecord }) {
  const { t } = useTranslation();
  const p = record.payload;
  const event = str(p, 'hook_event');
  const target = str(p, 'hook_target');
  const blocks = list(p, 'blocks').filter((b): b is string => typeof b === 'string' && !!b);
  const body = str(p, 'body');
  const segments = blocks.length ? blocks : body ? [body] : [];
  const exit = num(p, 'exit_code');
  const failed = exit !== null && exit !== 0;
  const stderr = str(p, 'stderr');
  const prevented = p.prevented_continuation === true;
  // 收尾那一轮叫起了哪几个 hook、各跑了多久。没说话的收尾卡上就剩这个，没有它，
  // 卡上会是一片空白，跟"什么都没发生"分不开。
  const infos = list(p, 'hook_infos').map(dict);
  // 三种"跑过但没留下话"的情形，各自标出来。它们占一屏里的大多数，所以**不铺纸、
  // 不撑高、默认收着**——看得见是底线，抢注意力不是。
  const silent = p.silent === true;
  const echo = p.echo === true;
  const quiet = p.quiet === true;
  const light = (silent || echo || quiet) && !failed && !prevented && !stderr;
  const [open, setOpen] = useState(failed || prevented || Boolean(stderr));
  // 正文与各段都空、也没出错的注入缩成一行「Hook <时机>」。
  const empty = light && !segments.length;
  const eventLabel = HOOK_EVENT_LABEL_KEY[event] ? t(HOOK_EVENT_LABEL_KEY[event]) : event;
  if (empty) {
    return (
      <article
        data-kind={record.kind}
        data-group="text"
        data-source="hook"
        data-testid="hook-inject"
        data-light="true"
        data-empty="true"
        className="sys-capsule min-w-0"
      >
        <button
          type="button"
          onClick={() => setOpen((v) => !v)}
          aria-expanded={open}
          className="sys-capsule-hd w-full"
        >
          <ChevronRight
            size={12}
            className={`shrink-0 transition-transform duration-200 ${open ? 'rotate-90' : ''}`}
          />
          <span className="sys-capsule-badge">Hook</span>
          <span className="min-w-0 truncate">
            {t('workbench.record.hookLine', { event: eventLabel })}
            {target ? ` · ${target}` : ''}
          </span>
          <Timestamp ts={record.ts} />
          <AgentPath path={record.agent_path} />
        </button>
        {open ? (
          <div className="sys-capsule-body space-y-0.5 text-[11px] text-text-muted">
            {infos.length ? (
              infos.map((info, i) => (
                <p key={i} className="flex gap-2 font-mono">
                  <span className="min-w-0 flex-1 truncate">{str(info, 'name')}</span>
                  <span className="shrink-0 tabular-nums">
                    {num(info, 'duration_ms') !== null
                      ? t('workbench.record.hookDuration', { n: num(info, 'duration_ms') })
                      : ''}
                  </span>
                </p>
              ))
            ) : (
              <p className="italic">
                {silent
                  ? t('workbench.record.hookSilent')
                  : echo
                    ? t('workbench.record.hookEcho')
                    : t('workbench.record.stopHookQuiet')}
              </p>
            )}
          </div>
        ) : null}
      </article>
    );
  }

  return (
    <article
      data-kind={record.kind}
      data-group="text"
      data-source="hook"
      data-testid="hook-inject"
      data-light={light ? 'true' : undefined}
      className={`sys-capsule min-w-0 ${failed ? `${ERR_BG} ${ERR_RING}` : ''}`}
    >
      <button
        type="button"
        onClick={() => setOpen((v) => !v)}
        aria-expanded={open}
        className="sys-capsule-hd w-full"
      >
        <ChevronRight
          size={12}
          className={`shrink-0 transition-transform duration-200 ${open ? 'rotate-90' : ''}`}
        />
        <span className="sys-capsule-badge">{t('workbench.record.hookInject')}</span>
        <span className="min-w-0 truncate text-text-secondary">
          {HOOK_EVENT_LABEL_KEY[event] ? t(HOOK_EVENT_LABEL_KEY[event]) : event}
          {target ? <span className="ml-1 font-mono text-text-muted">{target}</span> : null}
        </span>
        {silent ? (
          <span className="shrink-0 text-text-dim">{t('workbench.record.hookSilent')}</span>
        ) : null}
        {echo ? (
          <span className="shrink-0 text-text-dim">{t('workbench.record.hookEcho')}</span>
        ) : null}
        {quiet ? (
          <span className="shrink-0 text-text-dim">{t('workbench.record.stopHookQuiet')}</span>
        ) : null}
        {infos.length ? (
          <span className="shrink-0 font-mono tabular-nums text-text-dim">
            {t('workbench.record.stopHooksRan', { n: infos.length })}
          </span>
        ) : null}
        <Timestamp ts={record.ts} />
        {segments.length > 1 ? (
          <span className="shrink-0 rounded-full bg-bg-card px-2 py-[1px] font-mono tabular-nums text-text-muted">
            {t('workbench.record.segments', { n: segments.length })}
          </span>
        ) : null}
        {prevented ? (
          <span className={`shrink-0 rounded-full px-2 py-[1px] ${WAIT_BG} ${WAIT_TEXT}`}>
            {t('workbench.record.blockedStop')}
          </span>
        ) : null}
        {failed ? (
          <span
            className={`shrink-0 rounded-full px-2 py-[1px] tabular-nums ${ERR_BG} ${ERR_TEXT}`}
          >
            {t('workbench.record.exitCode', { code: exit })}
          </span>
        ) : null}
        <AgentPath path={record.agent_path} />
      </button>

      {open ? (
        <div className="sys-capsule-body space-y-2">
          {infos.length ? (
            <dl className="space-y-0.5 text-[11px]">
              {infos.map((info, i) => (
                <div key={i} className="flex gap-2">
                  <dt className="min-w-0 flex-1 truncate font-mono text-text-secondary">
                    {str(info, 'name')}
                  </dt>
                  <dd className="shrink-0 font-mono tabular-nums text-text-muted">
                    {num(info, 'duration_ms') !== null
                      ? t('workbench.record.hookDuration', { n: num(info, 'duration_ms') })
                      : ''}
                  </dd>
                </div>
              ))}
            </dl>
          ) : null}
          {segments.length ? (
            segments.map((text, i) => (
              <div
                key={i}
                className="max-h-[260px] min-w-0 max-w-full overflow-auto whitespace-pre-wrap break-words [overflow-wrap:anywhere] rounded-[6px] border border-border-color px-2.5 py-2 font-sans text-[13px] leading-[1.7] text-text-secondary"
              >
                {text}
              </div>
            ))
          ) : infos.length ? null : (
            <p className="font-sans text-[12px] italic text-text-muted">
              {t('workbench.record.hookSaidNothing')}
            </p>
          )}
          {stderr ? (
            <div>
              <p className={`mb-1 font-sans text-[11px] ${ERR_TEXT}`}>{t('workbench.record.stderr')}</p>
              <Mono text={stderr} />
            </div>
          ) : null}
        </div>
      ) : null}
    </article>
  );
}

/** 插话的三种下场各配一句人话与一个颜色。写的是**结果**，不是过程。 */
const QUEUE_STATE: Record<string, { key: string; tone: string }> = {
  absorbed: { key: 'workbench.record.queueState.absorbed', tone: `${DONE_BG} ${DONE_TEXT}` },
  submitted: { key: 'workbench.record.queueState.submitted', tone: `${DONE_BG} ${DONE_TEXT}` },
  pending: { key: 'workbench.record.queueState.pending', tone: `${WAIT_BG} ${WAIT_TEXT}` },
};

/**
 * 插话 —— 人在 agent 干活时打进去的那句话。
 *
 * 它跟别的注入内容不是一类东西：**这是人说的话**，只是因为当时 agent 正忙，引擎把它
 * 排了一下队。它在会话记录里没有「用户消息」那种形态，这张卡是它唯一的痕迹——所以
 * 正文默认摊开（跟其他发言一样），而不是折起来等人去点。
 *
 * 卡上必须写清下场。只说"排队"不说"后来怎么了"，人看到"排队"只会以为它还在等、或者
 * 压根没进去；而绝大多数插话在几秒内就已经送达、模型也照做了。
 */
function QueuedCommand({ record }: { record: WorkbenchRecord }) {
  const { t } = useTranslation();
  const p = record.payload;
  const state = QUEUE_STATE[str(p, 'queue_state')] ?? QUEUE_STATE.pending;
  const { text: afterBlocks, employees, skills, callbacks } = splitAllLeadingBlocks(str(p, 'body'));
  const { text, images } = splitAttachedImages(afterBlocks);
  const chip = <span className={`rounded-full px-2 py-[1px] ${state.tone}`}>{t(state.key)}</span>;

  if (callbacks.length > 0 && !text.trim() && !images.length) {
    return (
      <AsyncCallbackCards
        record={record}
        callbacks={callbacks}
        employees={employees}
        skills={skills}
        queueChip={chip}
      />
    );
  }

  const cardAnswer = parseCardAnswer(text);
  const bridge = cardAnswer ? null : parseWebBridgeContext(text);
  const proseText = bridge?.hasBridgeContext ? bridge.userPrompt : text;
  // 与「You said」同一种气泡：它就是人说的一句话，只是当时 agent 正忙
  const userShell = (
    <TextShell
      record={record}
      icon={<CornerDownRight size={12} />}
      label={t('workbench.record.youSaidWhileWorking')}
      labelTone={YOU_LABEL}
      tone={YOU_TONE}
      meta={chip}
    >
      <EmployeeQuotes employees={employees} />
      <SkillQuotes names={skills} />
      {cardAnswer ? (
        <CardAnswerBody answer={cardAnswer} />
      ) : (
        <>
          {proseText || (!bridge?.hasBridgeContext && !skills.length && !employees.length) ? (
            <Prose text={proseText} />
          ) : null}
          {bridge?.hasBridgeContext ? <WebBridgeContextView parsed={bridge} /> : null}
        </>
      )}
      <AttachedImages images={images} />
    </TextShell>
  );

  if (callbacks.length > 0) {
    return (
      <div className="min-w-0 space-y-2">
        <div data-minimap-part="agent" className="min-w-0">
          <AsyncCallbackCards record={record} callbacks={callbacks} queueChip={chip} />
        </div>
        <div data-minimap-part="user" className="min-w-0">
          {userShell}
        </div>
      </div>
    );
  }

  return userShell;
}

/**
 * 后台任务四种下场。完成是常态不给颜色，另外三种都要人回头看一眼。
 *
 * `card` 是整张卡的底：它落在「对话」那一档里，夹在人和 agent 的发言中间，从前那层
 * `bg-bg-subtle` 跟纸面几乎同色，一眼认不出这是一条外来的通知。**底色跟着下场走**——
 * 出错整卡报错红、叫停整卡告警橙；完成不上色，只用卡底加一圈边把它从正文里托出来，
 * 跟工具卡同一个形状。颜色预算照旧只花在要人做点什么的那两档上。
 */
const TASK_STATUS: Record<string, { key: string; tone: string; card: string }> = {
  completed: {
    key: 'workbench.record.taskStatus.completed',
    tone: `${DONE_BG} ${DONE_TEXT}`,
    card: TASK_CARD_NEUTRAL,
  },
  failed: {
    key: 'workbench.record.taskStatus.failed',
    tone: `${ERR_BG} ${ERR_TEXT}`,
    card: `${ERR_BG} ${ERR_RING}`,
  },
  killed: {
    key: 'workbench.record.taskStatus.killed',
    tone: `${ERR_BG} ${ERR_TEXT}`,
    card: `${ERR_BG} ${ERR_RING}`,
  },
  stopped: {
    key: 'workbench.record.taskStatus.stopped',
    tone: `${WAIT_BG} ${WAIT_TEXT}`,
    card: `${WAIT_BG} ${WAIT_RING}`,
  },
};

/**
 * 后台任务跑完了。
 *
 * 这条从前顶着「你说」出现，正文是一坨带尖括号的任务号与落盘路径——人看到的是自己
 * 说了一句机器话。它其实是引擎在报账：某个后台任务有下场了。摘要那一句是人话，摆
 * 出来；任务号与输出文件是给要追下去的人留的，折起来。
 */
function TaskNotification({ record }: { record: WorkbenchRecord }) {
  const { t } = useTranslation();
  const p = record.payload;
  const status = TASK_STATUS[str(p, 'task_status')];
  const file = str(p, 'output_file');
  return (
    <TextShell
      record={record}
      icon={<Zap size={12} />}
      label={t('workbench.record.taskNotification')}
      tone={status?.card ?? TASK_CARD_NEUTRAL}
      meta={
        status ? (
          <span className={`rounded-full px-2 py-[1px] ${status.tone}`}>{t(status.key)}</span>
        ) : undefined
      }
    >
      <p className="whitespace-pre-wrap break-words text-[13px] leading-[1.7] text-text-secondary">
        {str(p, 'body')}
      </p>
      {file ? (
        <p className="mt-1.5 break-all font-mono text-[11px] text-text-muted">{file}</p>
      ) : null}
    </TextShell>
  );
}

/**
 * 在本机跑的那条命令说了什么。
 *
 * 斜杠命令的回显与叹号直跑的输出是同一件事：命令跑在本机，结果贴回上下文。从前它顶着
 * 「你说」出现，正文外面还裹着一层 `<local-command-stdout>`——人会以为自己说了这句话。
 * 它是输出，所以走等宽块；默认折起来，因为对应的那条命令就在上一张卡上，多数时候看
 * 一眼命令就够了。
 */
function LocalCommandOutput({ record }: { record: WorkbenchRecord }) {
  const { t } = useTranslation();
  const p = record.payload;
  const stderr = str(p, 'stderr');
  const stdout = str(p, 'stdout') || str(p, 'body');
  return (
    <TextShell
      record={record}
      icon={<Terminal size={12} />}
      label={t('workbench.record.localCommandOutput')}
      tone="bg-bg-subtle"
      toneOpenOnly
      meta={
        stderr ? (
          <span className={`rounded-full px-2 py-[1px] ${ERR_BG} ${ERR_TEXT}`}>
            {t('workbench.record.stderr')}
          </span>
        ) : undefined
      }
      collapsible
      defaultOpen={false}
    >
      <Mono text={stdout} />
      {stderr ? (
        <div className="mt-1.5">
          <p className={`mb-1 text-[11px] ${ERR_TEXT}`}>{t('workbench.record.stderr')}</p>
          <Mono text={stderr} />
        </div>
      ) : null}
    </TextShell>
  );
}

function ContextInject({ record }: { record: WorkbenchRecord }) {
  const { t } = useTranslation();
  const p = record.payload;
  const files = list(p, 'files');
  const exit = num(p, 'exit_code');
  const unrecognized = p.unrecognized === true;
  const label = str(p, 'label') || str(p, 'channel') || t(KIND_LABEL_KEY['context.inject']);
  const channel = str(p, 'channel');
  const showChannel = channel && channel !== label;
  const [open, setOpen] = useState(false);
  return (
    <article
      data-kind={record.kind}
      data-group={KIND_GROUP[record.kind]}
      className="sys-capsule min-w-0"
    >
      <button
        type="button"
        onClick={() => setOpen((v) => !v)}
        aria-expanded={open}
        className="sys-capsule-hd w-full"
      >
        <ChevronRight
          size={12}
          className={`shrink-0 transition-transform duration-200 ${open ? 'rotate-90' : ''}`}
        />
        <span className="sys-capsule-badge">
          {unrecognized ? t('workbench.record.unrecognized', { label }) : label}
        </span>
        {showChannel ? <span className="min-w-0 truncate">{channel}</span> : null}
        {exit !== null ? (
          <span className="shrink-0 font-mono">{t('workbench.record.exitCode', { code: exit })}</span>
        ) : null}
        <Timestamp ts={record.ts} />
        <AgentPath path={record.agent_path} />
      </button>
      {open ? (
        <div className="sys-capsule-body">
          {files.length ? (
            <ul className="space-y-0.5 font-mono text-[12px] text-text-secondary">
              {files.map((f, i) => (
                <li key={i} className="break-all">
                  {typeof f === 'string' ? f : JSON.stringify(f)}
                </li>
              ))}
            </ul>
          ) : (
            (() => {
              const rawBody = str(p, 'body') || str(p, 'stdout');
              const parsed = splitAsyncCallbackBlocks(rawBody);
              if (parsed.callbacks.length > 0) {
                return (
                  <div className="min-w-0 space-y-2">
                    <AsyncCallbackCards record={record} callbacks={parsed.callbacks} />
                    {parsed.text.trim() ? <Mono text={parsed.text} /> : null}
                  </div>
                );
              }
              return <Mono text={rawBody} />;
            })()
          )}
        </div>
      ) : null}
    </article>
  );
}

export function GuardBlockCard({
  record,
  guard,
  compact = false,
  testId = 'guard-block-card',
}: {
  record: WorkbenchRecord;
  guard: RecordGuardBlockProjection;
  compact?: boolean;
  testId?: string;
}) {
  const { t } = useTranslation();
  const isSecret = guard.category === 'secret_leak_guard';
  const isPaused =
    guard.category === 'engine_unavailable_fail_closed' ||
    guard.category === 'high_risk_fail_closed';
  const toneCls = isSecret ? 'is-secret' : isPaused ? 'is-paused' : 'is-policy';
  const hideRaw = shouldHideGuardRaw(guard);

  return (
    <article
      data-testid={testId}
      data-record-id={record.id}
      data-guard-category={guard.category}
      data-guard-action={guard.action_summary_code}
      className={`guard-card ${toneCls} ${compact ? 'is-compact' : ''} min-w-0`}
      role="status"
    >
      <div className="guard-card-hd">
        <div className="guard-card-hd-l">
          {isSecret ? (
            <ShieldCheck size={14} strokeWidth={1.8} className="guard-card-ic" aria-hidden="true" />
          ) : (
            <ShieldAlert size={14} strokeWidth={1.8} className="guard-card-ic" aria-hidden="true" />
          )}
          <span className="guard-card-title">
            {t(`workbench.record.guardBlock.title.${guard.category}`)}
          </span>
          <span className="guard-card-badge">
            {t(`workbench.record.guardBlock.badge.${guard.category}`)}
          </span>
        </div>
        {record.ts ? <Timestamp ts={record.ts} /> : null}
      </div>

      <div className="guard-card-grid">
        <div className="guard-card-cell">
          <span className="guard-card-cell-k">{t('workbench.record.guardBlock.actionLabel')}</span>
          <p className="guard-card-cell-v">
            {t(`workbench.record.guardBlock.action.${guard.action_summary_code}`)}
          </p>
        </div>
        <div className="guard-card-cell">
          <span className="guard-card-cell-k">
            {t('workbench.record.guardBlock.guidanceLabel')}
          </span>
          <p className="guard-card-cell-v">
            {t(`workbench.record.guardBlock.guidance.${guard.guidance_code}`)}
          </p>
        </div>
      </div>

      {isSecret ? (
        <div className="guard-card-shields" data-testid="guard-four-shields">
          <span className="guard-shields-lbl">{t('workbench.record.guardBlock.shieldsTitle')}:</span>
          <span className="guard-shield-pill">{t('workbench.record.guardBlock.shield1')}</span>
          <span className="guard-shield-pill">{t('workbench.record.guardBlock.shield2')}</span>
          <span className="guard-shield-pill">{t('workbench.record.guardBlock.shield3')}</span>
          <span className="guard-shield-pill">{t('workbench.record.guardBlock.shield4')}</span>
        </div>
      ) : null}

      <div className="guard-card-ft">
        <Lock size={11} strokeWidth={1.8} className="shrink-0" aria-hidden="true" />
        <span>
          {hideRaw
            ? t('workbench.record.guardBlock.lockedFoot')
            : t('workbench.record.guardBlock.pausedFoot')}
        </span>
      </div>
    </article>
  );
}

function ToolCall({
  record,
  hideCallArgs = false,
}: {
  record: WorkbenchRecord;
  hideCallArgs?: boolean;
}) {
  const { t } = useTranslation();
  const hiddenCallIds = useContext(GuardHiddenCallIdsContext);
  const p = record.payload;
  const family = str(p, 'tool_family') || 'other';
  const callId = str(p, 'call_id');
  const ownGuard = projectGuardBlock(p);
  const redactArgs =
    hideCallArgs ||
    shouldHideGuardCallArgs(ownGuard) ||
    Boolean(callId && hiddenCallIds.has(callId));

  return (
    <ToolShell
      record={record}
      icon={redactArgs ? <Lock size={14} /> : toolIcon(family)}
      title={str(p, 'tool_name') || t('workbench.record.unnamedTool')}
      subtitle={
        redactArgs
          ? t('workbench.record.guardBlock.redactedCallPreview')
          : str(p, 'title') || previewArgs(dict(p.args))
      }
      chips={
        <span className="rounded-full bg-bg-subtle px-2 py-[1px] text-[11px] text-text-muted">
          {TOOL_FAMILY_LABEL_KEY[family] ? t(TOOL_FAMILY_LABEL_KEY[family]) : family}
        </span>
      }
      collapsible
      defaultOpen={false}
    >
      {redactArgs ? (
        <p
          data-testid="tool-call-redacted-body"
          className="flex items-center gap-1.5 text-[12px] text-text-muted"
        >
          <Lock size={12} className="shrink-0" aria-hidden="true" />
          <span>{t('workbench.record.guardBlock.redactedCallBody')}</span>
        </p>
      ) : (
        <Mono text={JSON.stringify(dict(p.args), null, 2)} />
      )}
    </ToolShell>
  );
}

function ToolResult({ record, sessionId }: { record: WorkbenchRecord; sessionId: string }) {
  const { t } = useTranslation();
  const p = record.payload;
  const guard = projectGuardBlock(p);
  const truncation = str(p, 'truncation') || 'none';
  const [raw, setRaw] = useState<string | null>(null);
  const [rawError, setRawError] = useState<string | null>(null);
  const [rawLoading, setRawLoading] = useState(false);

  // 防回显 ① & ②：命中结构化安全拦截投影时直接渲染纯双语人话护盾轻卡，
  // 物理不挂载原始输出正文与「查看原文」按钮（与后端 /raw 403 双闸对齐）。
  if (guard) {
    return (
      <div className="min-w-0">
        <GuardBlockCard record={record} guard={guard} />
      </div>
    );
  }

  // 原文按需取，且只有工具结果这条路有入口。报错卡永远没有这个按钮。
  const canFetchRaw = !shouldHideGuardRaw(guard) && record.raw_available && truncation !== 'none';

  const takeRaw = async () => {
    setRawLoading(true);
    setRawError(null);
    try {
      setRaw(JSON.stringify(await fetchWorkbenchRaw(sessionId, record.id), null, 2));
    } catch (e) {
      setRawError(e instanceof Error ? e.message : String(e));
    } finally {
      setRawLoading(false);
    }
  };

  const duration = formatDuration(num(p, 'duration_ms'));
  const status = str(p, 'status');
  const bodyText = str(p, 'body');
  // 失败的那一条自己摊开。其余收着——一次 Read 的输出两百行，一屏躺着七八次调用，
  // 全摊开的话人要滚过几千行才看得到 agent 下一句说了什么。
  const failed = status === 'error';
  // 内容被截断或被挪走的那几条也摊开：卡身里放着「取原文」，那是人拿回丢掉那段的
  // 唯一入口。收起来等于把补救办法藏在一次点击后面，而卡头上的徽章刚说完"没了"。
  const needsAction = failed || Boolean(truncation);
  const uiComponent =
    !record.agent_path.length && p.ui_component_delegated !== true
      ? parseUiComponentOutput(bodyText, p.ui_component_broken === true)
      : null;
  const imageGrids =
    !failed && !record.agent_path.length && p.ui_component_delegated !== true
      ? parseAllImageGridOutputs(bodyText)
      : [];
  return (
    <div className="min-w-0">
      <ToolShell
        record={record}
        icon={<Terminal size={14} />}
        title={str(p, 'tool_name') || t(KIND_LABEL_KEY['tool.result'])}
        subtitle={duration ? t('workbench.record.elapsed', { duration }) : undefined}
        headTone={failed ? ERR_BG : undefined}
        ringTone={failed ? ERR_RING : undefined}
        collapsible
        defaultOpen={needsAction}
        chips={
          <>
            <TruncationChip state={truncation} ref_={str(p, 'truncation_ref')} />
            <StatusChip status={status} />
          </>
        }
      >
        <Mono text={bodyText} />
        {canFetchRaw ? (
          <div className="mt-2">
            <button
              type="button"
              onClick={takeRaw}
              disabled={rawLoading}
              className="rounded-[3px] border border-border-color px-2 py-1 text-[11px] text-text-secondary hover:text-text-primary disabled:opacity-50"
            >
              {rawLoading ? t('workbench.record.fetchingRaw') : t('workbench.record.fetchRaw')}
            </button>
            {rawError ? <p className={`mt-1 text-[11px] ${ERR_TEXT}`}>{rawError}</p> : null}
            {raw ? (
              <div className="mt-2">
                <Mono text={raw} />
              </div>
            ) : null}
          </div>
        ) : null}
      </ToolShell>
      {imageGrids.map((grid, idx) => (
        <ImageGridCard key={`grid-${idx}`} block={grid} />
      ))}
      {uiComponent ? (
        uiComponent.ok ? (
          <DecisionCard
            block={uiComponent.block}
            recordId={record.id}
            reveal={p.ui_component_reveal === true}
          />
        ) : (
          <DecisionBroken
            raw={bodyText}
            reason={uiComponent.reason}
            rich={(s) => <Rich text={s} />}
          />
        )
      ) : null}
    </div>
  );
}

function SubagentDispatch({ record }: { record: WorkbenchRecord }) {
  const { t } = useTranslation();
  const p = record.payload;
  const stats = dict(p.stats);
  // 允许出现的量只有已发生的绝对数：调了几次工具、多少 token、跑了多久。
  const facts: string[] = [];
  const tokens = typeof stats.total_tokens === 'number' ? stats.total_tokens : null;
  const calls =
    typeof stats.total_tool_use_count === 'number' ? stats.total_tool_use_count : null;
  const spent =
    typeof stats.total_duration_ms === 'number' ? stats.total_duration_ms : num(p, 'duration_ms');
  if (calls !== null) facts.push(t('workbench.record.toolCalls', { n: calls }));
  if (tokens !== null) facts.push(t('workbench.record.tokens', { n: tokens }));
  if (spent !== null) {
    facts.push(t('workbench.record.spent', { duration: formatDuration(spent) }));
  }

  return (
    <ToolShell
      record={record}
      icon={<Bot size={14} />}
      title={str(p, 'agent_type') || t('workbench.record.subagent')}
      subtitle={str(p, 'description') || str(p, 'title')}
      headTone={ACCENT_BG}
      ringTone={ACCENT_RING}
      chips={<StatusChip status={str(p, 'status')} />}
      collapsible
      defaultOpen={false}
    >
      {facts.length ? (
        <p className="mb-2 font-mono text-[11px] text-text-muted">{facts.join(' · ')}</p>
      ) : null}
      {str(p, 'prompt') ? (
        <div className="mb-2">
          <p className="mb-1 text-[11px] text-text-muted">
            {t('workbench.record.dispatchPrompt')}
          </p>
          <Mono text={str(p, 'prompt')} />
        </div>
      ) : null}
      {str(p, 'content') || str(p, 'body') ? (
        <div>
          <p className="mb-1 text-[11px] text-text-muted">
            {t('workbench.record.dispatchResult')}
          </p>
          <Mono text={str(p, 'content') || str(p, 'body')} />
        </div>
      ) : null}
      {p.trace_available === false ? (
        <p className="mt-1.5 text-[11px] text-text-muted">{t('workbench.record.noTrace')}</p>
      ) : null}
    </ToolShell>
  );
}

function TodoSnapshot({ record }: { record: WorkbenchRecord }) {
  const { t } = useTranslation();
  const p = record.payload;
  const items = list(p, 'items');
  // 引擎被动重发的清单一个字没改也发，默认折叠；agent 主动写入的展开。
  const passive = str(p, 'source') === 'engine-reminder';
  return (
    <ToolShell
      record={record}
      icon={<ListChecks size={14} />}
      title={t(KIND_LABEL_KEY['todo.snapshot'])}
      subtitle={passive ? t('workbench.record.todoPassive') : t('workbench.record.todoActive')}
      chips={
        <span className="rounded-full bg-bg-subtle px-2 py-[1px] text-[11px] text-text-muted">
          {t('workbench.record.itemCount', { n: items.length })}
        </span>
      }
      collapsible
      defaultOpen={!passive}
    >
      <ul className="space-y-1">
        {items.map((item, i) => {
          const it = dict(item);
          const status = typeof it.status === 'string' ? it.status : '';
          const content =
            typeof it.content === 'string'
              ? it.content
              : typeof it.subject === 'string'
                ? it.subject
                : JSON.stringify(item);
          const done = status === 'completed';
          const doing = status === 'in_progress';
          return (
            <li key={i} className="flex items-start gap-2 text-[13px] leading-[1.72]">
              <span
                className={`mt-[5px] flex h-[13px] w-[13px] shrink-0 items-center justify-center rounded-[3px] border ${
                  doing ? 'border-transparent ' + ACCENT_BG : 'border-border-color'
                }`}
              >
                {doing ? (
                  <span className={`h-[5px] w-[5px] rounded-full ${ACCENT_TEXT} bg-current`} />
                ) : null}
                {done ? <span className="text-[11px] text-text-muted">✓</span> : null}
              </span>
              <span
                className={
                  done ? 'text-text-muted line-through' : 'break-words text-text-primary'
                }
              >
                {content}
              </span>
            </li>
          );
        })}
      </ul>
    </ToolShell>
  );
}

function PermissionOutcome({ record }: { record: WorkbenchRecord }) {
  const { t } = useTranslation();
  const p = record.payload;
  const guard = projectGuardBlock(p);
  if (guard) {
    return (
      <div className="min-w-0">
        <GuardBlockCard record={record} guard={guard} />
      </div>
    );
  }
  return (
    <ToolShell
      record={record}
      icon={<ShieldAlert size={14} />}
      title={str(p, 'tool_name') || t(KIND_LABEL_KEY['permission.outcome'])}
      subtitle={str(p, 'reason')}
      headTone={WAIT_BG}
      /* 正文只有一行「权限模式 X」，收起来省不下什么，还多一次点击。 */
      defaultOpen
      chips={
        <span className={`rounded-full px-2 py-[1px] text-[11px] ${WAIT_BG} ${WAIT_TEXT}`}>
          {str(p, 'decision') === 'denied'
            ? t('workbench.record.status.denied')
            : str(p, 'decision')}
        </span>
      }
    >
      {str(p, 'mode') ? (
        <p className="font-mono text-[11px] text-text-muted">
          {t('workbench.record.permMode', { mode: str(p, 'mode') })}
        </p>
      ) : null}
    </ToolShell>
  );
}

function MediaAttach({ record }: { record: WorkbenchRecord }) {
  const { t } = useTranslation();
  const p = record.payload;
  const name = str(p, 'display_name') || str(p, 'ref') || t(KIND_LABEL_KEY['media.attach']);
  const size = formatBytes(num(p, 'bytes'));
  return (
    <ToolShell
      record={record}
      icon={<Paperclip size={14} />}
      title={name}
      subtitle={str(p, 'media_type')}
      defaultOpen
      chips={
        size ? (
          <span className="rounded-full bg-bg-subtle px-2 py-[1px] text-[11px] text-text-muted">
            {size}
          </span>
        ) : null
      }
    >
      {str(p, 'ref') ? (
        <p className="break-all font-mono text-[12px] text-text-secondary">{str(p, 'ref')}</p>
      ) : null}
    </ToolShell>
  );
}

/**
 * 报错卡。**只有范围、代码、消息三行，没有「查看原文」入口。**
 *
 * 那条原文的响应头里带着 Cloudflare 的登录凭据。服务端对报错类取原文恒回 403，界面这
 * 一层连按钮都不渲染——两道都要有，任何一道都不许省。
 */
function ErrorCard({ record }: { record: WorkbenchRecord }) {
  const { t } = useTranslation();
  const p = record.payload;
  const scope = str(p, 'scope');
  const code = str(p, 'code');
  const isInformational = code === 'informational';
  const showCredentialWithheld =
    !isInformational && !(scope === 'engine' && code === 'informational');
  return (
    <article
      data-kind={record.kind}
      data-group="system"
      data-informational={isInformational ? 'true' : undefined}
      className={`min-w-0 rounded-[8px] px-3 py-2 ${
        isInformational
          ? `${DONE_BG} ring-1 ring-border-color`
          : `${ERR_BG} ${ERR_RING}`
      }`}
    >
      <header className="mb-1.5 flex items-center gap-2">
        {isInformational ? (
          <Info size={14} className={OK_TEXT} />
        ) : (
          <AlertTriangle size={14} className={ERR_TEXT} />
        )}
        <span
          className={`text-[13px] font-semibold ${isInformational ? OK_TEXT : ERR_TEXT}`}
        >
          {isInformational
            ? t('workbench.record.informationalNotice')
            : t(KIND_LABEL_KEY.error)}
        </span>
        <Timestamp ts={record.ts} />
        <span aria-hidden className="h-px flex-1 bg-border-color" />
        <AgentPath path={record.agent_path} />
      </header>
      <dl className="space-y-1 text-[12px]">
        <div className="flex gap-2">
          <dt className="w-12 shrink-0 text-text-muted">{t('workbench.record.errScope')}</dt>
          <dd className="min-w-0 break-words font-mono text-text-secondary">
            {scope}
          </dd>
        </div>
        <div className="flex gap-2">
          <dt className="w-12 shrink-0 text-text-muted">{t('workbench.record.errCode')}</dt>
          <dd className="min-w-0 break-words font-mono text-text-secondary">{code}</dd>
        </div>
        <div className="flex gap-2">
          <dt className="w-12 shrink-0 text-text-muted">{t('workbench.record.errMessage')}</dt>
          <dd className="min-w-0 whitespace-pre-wrap break-words text-text-primary">
            {str(p, 'message')}
          </dd>
        </div>
      </dl>
      {showCredentialWithheld ? (
        <p className="mt-2 flex items-center gap-1 text-[11px] text-text-muted">
          <Lock size={11} />
          {t('workbench.record.rawWithheld')}
        </p>
      ) : null}
    </article>
  );
}

function Interrupt({ record }: { record: WorkbenchRecord }) {
  const { t } = useTranslation();
  const p = record.payload;
  const phase = str(p, 'phase');
  const phaseText =
    phase === 'tool' || phase === 'tool-executing'
      ? t('workbench.record.phaseTool')
      : phase === 'generating'
        ? t('workbench.record.phaseGenerating')
        : '';
  return (
    <div
      data-kind={record.kind}
      data-group="system"
      className="flex min-w-0 items-center gap-2 py-1"
    >
      <span className="h-px flex-1 border-t border-dashed border-border-color" />
      <span className="inline-flex shrink-0 items-center gap-1.5 rounded-full bg-bg-subtle px-2.5 py-1 text-[11px] text-text-secondary">
        <Scissors size={11} />
        {t('workbench.record.interrupted')}
        {phaseText ? <span className="text-text-muted">· {phaseText}</span> : null}
        <span className="font-mono text-text-muted">{formatClock(record.ts)}</span>
      </span>
      <span className="h-px flex-1 border-t border-dashed border-border-color" />
    </div>
  );
}

/**
 * 会话上发生的状态变更，以及引擎给自己留的那些坐标行。
 *
 * 两类摆在同一种行里，但读法不同：**状态变更有前值**（模式从 A 换成 B），**坐标行没有**
 * （续接位置指向哪条记录，本来就不存在"从哪儿变过来"）。所以箭头只在真的换了值时出现
 * ——给坐标行摆箭头等于谎称它动过。
 *
 * 还有第三种：**值没变、引擎照旧重写了一遍**。这种一场会话里能有两三百条（实测标题写了
 * 262 次，取值自始至终只有一个）。它们从前整条不出卡，人读到的是"标题定过一次"；实际
 * 发生的是"每轮都重写了一遍"。现在都在，只是标一句"原值重写"并且整行退到最淡那一档
 * ——看得见，但不跟真的变更抢。
 */
const STATE_FIELD_KEY: Record<string, string> = {
  title: 'workbench.record.stateField.title',
  model: 'workbench.record.stateField.model',
  agent: 'workbench.record.stateField.agent',
  mode: 'workbench.record.stateField.mode',
  'permission-mode': 'workbench.record.stateField.permissionMode',
  'last-prompt': 'workbench.record.stateField.lastPrompt',
  'queue-operation': 'workbench.record.stateField.queueOperation',
  'file-history-snapshot': 'workbench.record.stateField.fileHistorySnapshot',
  'file-history-delta': 'workbench.record.stateField.fileHistoryDelta',
  'bridge-session': 'workbench.record.stateField.bridgeSession',
  'pr-link': 'workbench.record.stateField.prLink',
  'frame-link': 'workbench.record.stateField.frameLink',
};

/**
 * 插话队列里入队的那一行 —— 人在 agent 忙时打进去的那句话，最早落进会话的样子。
 *
 * 输入区的信封见到这一行就退场，此后那句话只在这里看得见，所以它不能再是一行灰字：
 * 原文完整摊开，旁边写下场。还在排的时候按插话卡的样子摆（对话档也摆它）；已经被并入或
 * 发出，后面自有插话卡或那一轮的「你说」接着站，这里退成一行记账，原文与下场照旧写着。
 * 下场由记录流按后面的出队、移除行推出来（见 `queueOutcomes`）。
 */
function QueuedInput({ record, content }: { record: WorkbenchRecord; content: string }) {
  const { t } = useTranslation();
  const raw = str(record.payload, 'queue_state');
  const state = QUEUE_STATE[raw] ?? QUEUE_STATE.pending;
  // 正文里带着服务端拼的图片路径段。与插话卡、人发言走同一条拆图：排队这段时间人该
  // 看见自己刚发的那张图，而不是一串十六进制路径。
  const { text: afterBlocks, employees, skills, callbacks } = splitAllLeadingBlocks(content);
  const { text, images } = splitAttachedImages(afterBlocks);
  const chip = (
    <span className={`rounded-full px-2 py-[1px] ${state.tone}`}>{t(state.key)}</span>
  );
  const bridge = parseWebBridgeContext(text);
  const proseText = bridge.hasBridgeContext ? bridge.userPrompt : text;
  const settledText = bridge.hasBridgeContext
    ? stripTextQuoteBlocks(bridge.userPrompt) || '[网页上下文]'
    : stripTextQuoteBlocks(stripWebBridgeContext(text));

  if (raw === 'pending' || !raw) {
    if (callbacks.length > 0 && !text.trim() && !images.length) {
      return (
        <AsyncCallbackCards
          record={record}
          callbacks={callbacks}
          employees={employees}
          skills={skills}
          queueChip={chip}
        />
      );
    }
    const userShell = (
      <TextShell
        record={record}
        icon={<CornerDownRight size={12} />}
        label={t('workbench.record.youSaidWhileWorking')}
        labelTone={YOU_LABEL}
        tone={YOU_TONE}
        meta={chip}
      >
        <EmployeeQuotes employees={employees} />
        <SkillQuotes names={skills} />
        {proseText || (!bridge.hasBridgeContext && !skills.length && !employees.length) ? (
          <Prose text={proseText} />
        ) : null}
        {bridge.hasBridgeContext ? <WebBridgeContextView parsed={bridge} /> : null}
        <AttachedImages images={images} />
      </TextShell>
    );
    if (callbacks.length > 0) {
      return (
        <div className="min-w-0 space-y-2">
          <AsyncCallbackCards record={record} callbacks={callbacks} queueChip={chip} />
          {userShell}
        </div>
      );
    }
    return userShell;
  }
  return (
    <SystemShell
      record={record}
      icon={<CornerDownRight size={11} className="text-text-muted" />}
      label={
        <span className="text-text-secondary">
          {t('workbench.record.stateField.queueOperation')}
        </span>
      }
      meta={
        <span className="flex min-w-0 items-center gap-2">
          <span className="shrink-0 text-[11px]">{chip}</span>
          <span className="truncate text-text-secondary">
            {[
              ...employees.map((e) => `@${e.id}`),
              ...skills.map((n) => `/${n}`),
              ...callbacks.map(
                (cb) =>
                  `[${cb.jobId || cb.employeeId || cb.kind}] ${cb.taskTitle || cb.targetSessionId}`
              ),
              settledText,
            ]
              .filter(Boolean)
              .join(' ')}
          </span>
        </span>
      }
    />
  );
}

function SessionState({ record }: { record: WorkbenchRecord }) {
  const q = queueOpOf(record);
  if (q?.op === 'enqueue' && q.content) return <QueuedInput record={record} content={q.content} />;
  return <StateRow record={record} />;
}

function StateRow({ record }: { record: WorkbenchRecord }) {
  const { t } = useTranslation();
  const p = record.payload;
  const from = str(p, 'from');
  const to = str(p, 'to');
  const field = str(p, 'field');
  const repeat = p.repeat === true;
  const pointer = p.pointer === true;
  // 重写与坐标行都退一档：一屏里它们占多数，跟真正的状态变更同色会把变更淹掉。
  const quiet = repeat || pointer;
  return (
    <SystemShell
      record={record}
      icon={<Circle size={7} className="text-text-muted" />}
      label={
        <span className={quiet ? 'text-text-muted' : 'text-text-secondary'}>
          {STATE_FIELD_KEY[field] ? t(STATE_FIELD_KEY[field]) : field}
        </span>
      }
      meta={
        <span className="font-mono">
          {from ? `${from} → ` : ''}
          <span className={quiet ? 'text-text-muted' : 'text-text-primary'}>
            {to || t('workbench.record.emptyValue')}
          </span>
          {repeat ? (
            <span className="ml-2 not-italic text-text-dim">
              {t('workbench.record.stateRepeat')}
            </span>
          ) : null}
        </span>
      }
    />
  );
}

function ContextCompact({ record }: { record: WorkbenchRecord }) {
  const { t } = useTranslation();
  const p = record.payload;
  const before = num(p, 'tokens_before');
  const after = num(p, 'tokens_after');
  return (
    <SystemShell
      record={record}
      icon={<Minimize2 size={12} className="text-text-muted" />}
      label={
        <span className="text-text-secondary">{t(KIND_LABEL_KEY['context.compact'])}</span>
      }
      meta={
        <span className="font-mono">
          {str(p, 'trigger') ? `${str(p, 'trigger')} · ` : ''}
          {before !== null ? t('workbench.record.compactBefore', { n: before }) : ''}
          {before !== null && after !== null ? ' → ' : ''}
          {after !== null ? t('workbench.record.compactAfter', { n: after }) : ''}
        </span>
      }
      collapsible
    >
      <Prose text={str(p, 'summary_text')} />
    </SystemShell>
  );
}

function CallEnvelope({ record }: { record: WorkbenchRecord }) {
  const { t } = useTranslation();
  const p = record.payload;
  const facts: string[] = [];
  const duration = formatDuration(num(p, 'duration_ms'));
  if (duration) facts.push(t('workbench.record.spent', { duration }));
  const messages = num(p, 'message_count');
  if (messages !== null) facts.push(t('workbench.record.messageCount', { n: messages }));
  if (str(p, 'finish_reason')) {
    facts.push(t('workbench.record.finishReason', { reason: str(p, 'finish_reason') }));
  }
  const tokens = dict(p.tokens);
  for (const [key, labelKey] of [
    ['input', 'workbench.record.tokenIn'],
    ['output', 'workbench.record.tokenOut'],
  ] as const) {
    const v = tokens[key];
    if (typeof v === 'number') {
      facts.push(t('workbench.record.tokenFact', { label: t(labelKey), n: v }));
    }
  }
  const starts = num(p, 'step_start_count');
  const finishes = num(p, 'step_finish_count');
  if (starts !== null && finishes !== null && starts !== finishes) {
    facts.push(t('workbench.record.markersMissing'));
  }
  const phase = str(p, 'phase');
  return (
    <SystemShell
      record={record}
      icon={<Clock size={11} className="text-text-muted" />}
      label={
        <span className="text-text-muted">
          {t(KIND_LABEL_KEY['call.envelope'])}
          {phase === 'start'
            ? t('workbench.record.phaseStart')
            : phase === 'finish'
              ? t('workbench.record.phaseFinish')
              : ''}
        </span>
      }
      meta={<span className="font-mono">{facts.join(' · ')}</span>}
    />
  );
}

/** 千分位。六位数字连成一串谁也读不出量级，而这一格全是六七位的数。 */
function formatTokens(n: number): string {
  // 分位符固定用英文那一套：中文环境下的分位也是逗号，两种语言看到的是同一个形状。
  return n.toLocaleString('en-US');
}

/**
 * 一次调用返回后的用量刻度。**它就是一条分隔线，中间写上下文水位。**
 *
 * 原型在这个位置画的就是一行横线。这个数原先还带着"累计"和本轮四项明细，摆成一张可
 * 展开的卡；可累计是整场一个数，常驻在输入框右下那边就够，不必每一轮重写一遍，而本轮
 * 明细几乎总贴着水位走。留下的这一个数是这一刻真正在动的那一个：这场此刻占的上下文。
 *
 * 一个百分比都不出现：本文件第 3 条纪律，界面不呈现任何进度，只报已发生的绝对数。
 */
function UsageTick({ record }: { record: WorkbenchRecord }) {
  const { t } = useTranslation();
  const context = num(record.payload, 'context_tokens');
  return (
    <div
      data-kind={record.kind}
      data-group="system"
      data-testid="usage-tick-line"
      className="flex min-w-0 items-center gap-2 px-3 py-0.5 text-[11px] text-text-dim"
    >
      <span aria-hidden className="h-px flex-1 bg-border-color" />
      {/* 这一格是整场里唯一持续跳动的数：每来一次用量心跳就换一个值，位数一变
          （`9,900` → `10,000`）两边的分割线就跟着横移，读的人眼睛被拽一下。
          等宽数字把这一格钉死。 */}
      <span className="shrink-0 whitespace-nowrap tabular-nums">
        {t('workbench.record.usage.context')} {context === null ? '—' : formatTokens(context)}
      </span>
      <span aria-hidden className="h-px flex-1 bg-border-color" />
    </div>
  );
}

// ── 连续同类合并 ──────────────────────────────────────────────────────
/** 工具框里的一行：一次调用和它的结果（按 `call_id` 配对）。 */
export interface ToolRow {
  call: WorkbenchRecord | null;
  result: WorkbenchRecord | null;
}

/**
 * 工具框里的一行：图标 · 工具名 · 参数预览 · 耗时。结果还没到写「running…」。
 *
 * 点一行摊开成原来的调用卡与结果卡——框只是把一串调用收紧，内容一样不少。
 */
function ToolRunLine({
  row,
  sessionId,
  live,
  aborted = false,
  highlighted = false,
}: {
  row: ToolRow;
  sessionId: string;
  /** 这一框是记录流的最后一段：结果没到说明它还在跑。不是的话只是没留下结果。 */
  live: boolean;
  /** 该条工具调用为异常中断点（进程中途退场且无配对结果）。 */
  aborted?: boolean;
  /** 「定位中断点」触发的短暂红框聚焦闪烁。 */
  highlighted?: boolean;
}) {
  const { t } = useTranslation();
  const hiddenCallIds = useContext(GuardHiddenCallIdsContext);
  const [open, setOpen] = useState(false);
  const call = row.call?.payload ?? {};
  const result = row.result?.payload ?? {};
  const rowGuard = projectGuardBlock(result) ?? projectGuardBlock(call);
  const pairedCallId = str(call, 'call_id') || str(result, 'call_id');
  const hideArgs =
    shouldHideGuardCallArgs(rowGuard) ||
    Boolean(pairedCallId && hiddenCallIds.has(pairedCallId));
  const name = str(call, 'tool_name') || str(result, 'tool_name') || t('workbench.record.unnamedTool');
  const family = str(call, 'tool_family') || 'other';
  const preview = hideArgs
    ? t('workbench.record.guardBlock.redactedCallPreview')
    : str(call, 'title') || previewArgs(dict(call.args));
  const status = str(result, 'status');
  const elapsed =
    num(result, 'duration_ms') ??
    (row.call && row.result && row.result.ts >= row.call.ts ? row.result.ts - row.call.ts : null);
  const failed = status === 'error';
  const isAborted = aborted && !row.result;
  const recordId = row.call?.id ?? row.result?.id;
  const resultBody = str(result, 'body');
  const uiComponent =
    !rowGuard &&
    row.result &&
    !row.result.agent_path.length &&
    result.ui_component_delegated !== true
      ? parseUiComponentOutput(resultBody, result.ui_component_broken === true)
      : null;
  const imageGrids =
    !rowGuard &&
    !failed &&
    row.result &&
    !row.result.agent_path.length &&
    result.ui_component_delegated !== true
      ? parseAllImageGridOutputs(resultBody)
      : [];
  return (
    <li
      className="min-w-0"
      data-record-id={recordId}
      data-tool-aborted={isAborted ? 'true' : undefined}
    >
      <button
        type="button"
        onClick={() => setOpen((v) => !v)}
        aria-expanded={open}
        data-testid="tool-run-line"
        data-tool-aborted={isAborted ? 'true' : undefined}
        /* 这一行住在 `tool-run` 那个 `overflow-hidden` 的框里：全局外扩 3px 的焦点环
           一落到行上就被框边切掉半圈。补一圈内收环（`--focus-ring-inset`），框边切不到它。 */
        className={`flex w-full min-w-0 items-center gap-2 px-3 py-1 text-left hover:bg-bg-hover focus-visible:outline-none focus-visible:[box-shadow:var(--focus-ring),var(--focus-ring-inset)] ${
          isAborted
            ? `tool-aborted${highlighted ? ' tool-abort-flash' : ''}`
            : failed
              ? ERR_BG
              : ''
        }`}
      >
        <ChevronRight
          size={11}
          className={`shrink-0 text-text-dim transition-transform duration-200 ${open ? 'rotate-90' : ''}`}
        />
        <span className={`shrink-0 ${isAborted ? 'text-accent-error' : 'text-text-muted'}`}>
          {toolIcon(family)}
        </span>
        <span className="shrink-0 font-mono text-[12px] font-semibold text-text-primary">{name}</span>
        <span className="min-w-0 flex-1 truncate font-mono text-[11px] text-text-muted">{preview}</span>
        {row.result ? (
          <span className="flex shrink-0 items-center gap-1.5 font-mono text-[11px] text-text-muted">
            {elapsed !== null ? formatDuration(elapsed) : null}
            {failed || status === 'denied' || status === 'interrupted' ? (
              <StatusChip status={status} />
            ) : null}
          </span>
        ) : isAborted ? (
          <span data-testid="tool-aborted-badge" className="tool-aborted-badge">
            {t('workbench.abort.toolBadge')}
          </span>
        ) : (
          <span className="shrink-0 text-[11px] text-text-muted">
            {live ? t('workbench.record.toolRunning') : t('workbench.record.toolNoResult')}
          </span>
        )}
      </button>
      {!open && imageGrids.length > 0 ? (
        <div className="min-w-0 px-3 pb-2">
          {imageGrids.map((grid, idx) => (
            <ImageGridCard key={`grid-${idx}`} block={grid} />
          ))}
        </div>
      ) : null}
      {!open && uiComponent && row.result ? (
        <div className="min-w-0 px-3 pb-2">
          {uiComponent.ok ? (
            <DecisionCard
              block={uiComponent.block}
              recordId={row.result.id}
              recordSessionId={row.result.session_id}
              reveal={result.ui_component_reveal === true}
            />
          ) : (
            <DecisionBroken
              raw={resultBody}
              reason={uiComponent.reason}
              rich={(s) => <Rich text={s} />}
            />
          )}
        </div>
      ) : null}
      {open ? (
        <div className="min-w-0 space-y-1 px-3 pb-2 pt-1">
          {row.call ? (
            <RecordCardInner
              record={row.call}
              sessionId={sessionId}
              hideCallArgs={hideArgs}
            />
          ) : null}
          {row.result ? <RecordCardInner record={row.result} sessionId={sessionId} /> : null}
        </div>
      ) : null}
    </li>
  );
}

/**
 * 连续的工具调用并进一个框，每行一条。
 *
 * 调用与结果之间常夹着空正文的 hook 注入、用量刻度、空的思考——它们不打断这一框，但也
 * 不藏起来：框底写明并进了几条，点开按原顺序摊回原卡片。
 */
export function ToolRun({
  rows,
  extras,
  sessionId,
  live,
  abortedCallId = null,
  forceOpenSeq = 0,
  highlightedCallId = null,
}: {
  rows: ToolRow[];
  /** 夹在调用之间、被一并收进框里的其余记录。 */
  extras: WorkbenchRecord[];
  sessionId: string;
  live: boolean;
  /** 当前会话工具异常中断的 tool.call record id（命中时默认展开并标红）。 */
  abortedCallId?: string | null;
  /** 外部「定位中断点」序号变化时强制展开包含中断工具的折箱。 */
  forceOpenSeq?: number;
  /** 短暂高亮闪烁的目标 tool.call record id。 */
  highlightedCallId?: string | null;
}) {
  const { t } = useTranslation();
  const hasAborted = Boolean(
    abortedCallId && rows.some((r) => r.call?.id === abortedCallId && !r.result)
  );
  const [open, setOpen] = useState(() => hasAborted);
  const [showExtras, setShowExtras] = useState(false);

  useEffect(() => {
    if (hasAborted) setOpen(true);
  }, [hasAborted, forceOpenSeq]);

  const hiddenCallIds = useContext(GuardHiddenCallIdsContext);
  let totalMs = 0;
  let errCount = 0;
  let deniedCount = 0;
  let guardCount = 0;
  let firstPreview = '';
  let exposedGuard: { record: WorkbenchRecord; guard: RecordGuardBlockProjection } | null = null;

  for (const r of rows) {
    const c = r.call?.payload ?? {};
    const res = r.result?.payload ?? {};
    const rowGuard = projectGuardBlock(res) ?? projectGuardBlock(c);
    const pairedCallId = str(c, 'call_id') || str(res, 'call_id');
    const hideArgs =
      shouldHideGuardCallArgs(rowGuard) ||
      Boolean(pairedCallId && hiddenCallIds.has(pairedCallId));
    const status = str(res, 'status');
    const ms =
      num(res, 'duration_ms') ??
      (r.call && r.result && r.result.ts >= r.call.ts ? r.result.ts - r.call.ts : null);
    if (ms !== null && ms > 0) totalMs += ms;
    if (rowGuard) {
      guardCount += 1;
      const targetRec = r.result ?? r.call;
      if (
        targetRec &&
        (!exposedGuard ||
          (exposedGuard.guard.category !== 'secret_leak_guard' &&
            rowGuard.category === 'secret_leak_guard'))
      ) {
        exposedGuard = { record: targetRec, guard: rowGuard };
      }
    } else {
      if (status === 'error') errCount += 1;
      if (status === 'denied') deniedCount += 1;
    }
    if (!firstPreview && !hideArgs) {
      const nm = str(c, 'tool_name') || str(res, 'tool_name');
      const arg = str(c, 'title') || previewArgs(dict(c.args));
      firstPreview = `${nm} ${arg}`.trim();
    }
  }
  if (!firstPreview && guardCount > 0) {
    firstPreview = t('workbench.record.guardBlock.runHeaderSummary');
  }
  const firstTs = (rows[0]?.call ?? rows[0]?.result)?.ts ?? 0;

  return (
    <section
      data-testid="turn-tools-rail"
      data-has-aborted={hasAborted ? 'true' : undefined}
      data-has-guard={guardCount > 0 ? 'true' : undefined}
      className="turn-tools min-w-0"
    >
      <button
        type="button"
        data-testid="turn-tools-toggle"
        onClick={() => setOpen((v) => !v)}
        aria-expanded={open}
        className="turn-tools-hd"
      >
        <ChevronRight
          size={12}
          className={`shrink-0 transition-transform duration-200 ${open ? 'rotate-90' : ''}`}
        />
        <span className="cnt">{t('workbench.record.toolRunCount', { count: rows.length })}</span>
        {totalMs > 0 ? <span className="dur">{formatDuration(totalMs)}</span> : null}
        {hasAborted ? (
          <span data-testid="tool-run-abort-pill" className="err-pill">
            {t('workbench.abort.toolPill')}
          </span>
        ) : null}
        {guardCount > 0 ? (
          <span data-testid="tool-run-guard-pill" className="warn-pill">
            {t('workbench.record.guardBlock.runPill', { count: guardCount })}
          </span>
        ) : null}
        {errCount > 0 ? (
          <span className="err-pill">
            {errCount} {t('workbench.record.status.error')}
          </span>
        ) : null}
        {deniedCount > 0 ? (
          <span className="warn-pill">
            {deniedCount} {t('workbench.record.status.denied')}
          </span>
        ) : null}
        {firstPreview ? <span className="preview truncate">{firstPreview}</span> : <span className="flex-1" />}
        {firstTs ? <Timestamp ts={firstTs} /> : null}
      </button>
      {!open && exposedGuard ? (
        <div className="px-2.5 pb-2 pt-1.5" data-testid="tool-run-exposed-guard-wrap">
          <GuardBlockCard
            record={exposedGuard.record}
            guard={exposedGuard.guard}
            compact
            testId="tool-run-exposed-guard-card"
          />
        </div>
      ) : null}
      {open ? (
        <div data-testid="tool-run" className="turn-tools-list">
          <ul className="divide-y divide-border-color">
            {rows.map((row, i) => {
              const callId = row.call?.id ?? null;
              return (
                <ToolRunLine
                  key={(row.call ?? row.result)?.id ?? i}
                  row={row}
                  sessionId={sessionId}
                  live={live}
                  aborted={Boolean(abortedCallId && callId === abortedCallId && !row.result)}
                  highlighted={Boolean(highlightedCallId && callId === highlightedCallId)}
                />
              );
            })}
          </ul>
          {extras.length ? (
            <div className="border-t border-border-color">
              <button
                type="button"
                onClick={() => setShowExtras((v) => !v)}
                aria-expanded={showExtras}
                data-testid="tool-run-extras"
                className="flex w-full items-center gap-1 px-3 py-1 text-left text-[11px] text-text-dim hover:text-text-secondary focus-visible:outline-none focus-visible:[box-shadow:var(--focus-ring),var(--focus-ring-inset)]"
              >
                <ChevronRight
                  size={11}
                  className={`transition-transform duration-200 ${showExtras ? 'rotate-90' : ''}`}
                />
                {t('workbench.record.toolRunExtras', { count: extras.length })}
              </button>
              {showExtras ? (
                <div className="space-y-1 px-3 pb-2">
                  {extras.map((r) => (
                    <RecordCardInner key={r.id} record={r} sessionId={sessionId} />
                  ))}
                </div>
              ) : null}
            </div>
          ) : null}
        </div>
      ) : null}
    </section>
  );
}

/**
 * 连续的系统记录压成一行：「N system records · turn 1 min 50 s」。
 *
 * 后半句挑这一段里最能说明问题的一项：有调用边界取这一轮耗时，否则有用量刻度取上下文。
 * 点开摊回原卡片。报错不进这里——它是要人注意的那一档。
 */
export function SystemRun({
  records,
  sessionId,
}: {
  records: WorkbenchRecord[];
  sessionId: string;
}) {
  const { t } = useTranslation();
  const [open, setOpen] = useState(false);
  let fact = '';
  for (const r of records) {
    if (r.kind === 'call.envelope') {
      const d = formatDuration(num(r.payload, 'duration_ms'));
      if (d) fact = t('workbench.record.systemRunTurn', { duration: d });
    }
  }
  if (!fact) {
    for (let i = records.length - 1; i >= 0; i -= 1) {
      const n = records[i].kind === 'usage.tick' ? num(records[i].payload, 'context_tokens') : null;
      if (n !== null) {
        fact = t('workbench.record.systemRunContext', { n: formatTokens(n) });
        break;
      }
    }
  }
  return (
    <section data-testid="system-run" className="sys-capsule min-w-0">
      <button
        type="button"
        onClick={() => setOpen((v) => !v)}
        aria-expanded={open}
        className="sys-capsule-hd w-full"
      >
        <ChevronRight
          size={11}
          className={`shrink-0 transition-transform duration-200 ${open ? 'rotate-90' : ''}`}
        />
        <span className="sys-capsule-badge">
          {t('workbench.record.systemRunCount', { count: records.length })}
        </span>
        {fact ? <span className="min-w-0 truncate font-mono">· {fact}</span> : null}
        <Timestamp ts={records[0]?.ts ?? 0} />
      </button>
      {open ? (
        <div className="sys-capsule-body space-y-1">
          {records.map((r) => (
            <RecordCardInner key={r.id} record={r} sessionId={sessionId} />
          ))}
        </div>
      ) : null}
    </section>
  );
}

// ── 分发 ──────────────────────────────────────────────────────────────
/**
 * 说话人怎么称呼。只有主会话里的人与 agent 两种发言换叫法，子 agent 照旧。
 *
 * Teams 页两栏各说各的：左栏「You said / Your agent replied」，右栏「Your teammate said /
 * Their agent replied」。会话页不提供，照现状。走上下文而不是逐层传参：卡片是记忆化的，
 * 叫法对一整栏是同一个值，不值得让两百张卡都多收一个参数。
 */
export interface RecordVoice {
  user: string;
  agent: string;
}

export const RecordVoiceContext = createContext<RecordVoice | null>(null);

/**
 * 某几条记录整条换一种画法：返回非空就用它代替这张卡。
 *
 * Teams 页用它把带核实行的用户发言画成「Your request」卡（右栏）或队友请求块（左栏）。
 * 会话页不提供，一条都不换。
 */
export type RecordOverride = (record: WorkbenchRecord) => ReactNode | null;

export const RecordOverrideContext = createContext<RecordOverride | null>(null);

export interface RecordCardProps {
  record: WorkbenchRecord;
  /** 取原文要带会话编号——记录编号自己定位不到档案。 */
  sessionId: string;
  /** 仅当前会话处于流式输出且为末尾 `agent.say` 时传 `true`。 */
  streaming?: boolean;
  /** 主会话 `agent.say` 的视觉层级：最终交付 / 历史过程 / 运行态末条过程。 */
  progressState?: AgentSayProgressState;
  /** Top-2 防回显：由配对安全拦截结果显式传入时强制脱敏 ToolCall 参数。 */
  hideCallArgs?: boolean;
}

/**
 * 一条记录 = 一张卡。**必须记忆化**：中栏一屏挂着两百张卡，agent 每吐一条新记录就要
 * 重渲染一次整栏；不记忆化的话那两百张全部重跑一遍分发与格式化，追加越密越卡，正是
 * "会话在跑的时候滚动很慢"的那一半原因。记录对象翻出来就不再改动，按引用比就够。
 */
function RecordCardInner({
  record,
  sessionId,
  streaming = false,
  progressState,
  hideCallArgs = false,
}: RecordCardProps) {
  const override = useContext(RecordOverrideContext);
  const special = override ? override(record) : null;
  if (special) return <>{special}</>;
  switch (record.kind) {
    // 文本类
    case 'user.say':
      return <UserSay record={record} />;
    case 'agent.say':
      return <AgentSay record={record} streaming={streaming} progressState={progressState} />;
    case 'agent.think':
      return <AgentThink record={record} />;
    case 'context.inject':
      // 旁路注入自成一格。判据是数据层给的 `source`，界面 NEVER 靠标签名反推——
      // 标签是给人看的，改一个字就会把归类改掉。
      // 插话自成一格：判据取数据层给的 `channel`，界面 NEVER 靠标签名反推——
      // 标签是给人看的，改一个字就会把归类改掉。
      if (record.payload.channel === 'queued_command') {
        return <QueuedCommand record={record} />;
      }
      if (record.payload.source === 'task-notification') {
        return <TaskNotification record={record} />;
      }
      if (record.payload.source === 'local-command') {
        return <LocalCommandOutput record={record} />;
      }
      return record.payload.source === 'hook' ? (
        <HookInject record={record} />
      ) : (
        <ContextInject record={record} />
      );
    // 工具类
    case 'tool.call':
      return <ToolCall record={record} hideCallArgs={hideCallArgs} />;
    case 'tool.result':
      return <ToolResult record={record} sessionId={sessionId} />;
    case 'subagent.dispatch':
      return <SubagentDispatch record={record} />;
    case 'todo.snapshot':
      return <TodoSnapshot record={record} />;
    case 'permission.outcome':
      return <PermissionOutcome record={record} />;
    case 'media.attach':
      return <MediaAttach record={record} />;
    // 系统类
    case 'error':
      return <ErrorCard record={record} />;
    case 'interrupt':
      return <Interrupt record={record} />;
    case 'session.state':
      return <SessionState record={record} />;
    case 'context.compact':
      return <ContextCompact record={record} />;
    case 'call.envelope':
      return <CallEnvelope record={record} />;
    case 'usage.tick':
      return <UsageTick record={record} />;
    default:
      // 十六种之外的形态在核心数据层就被拦住了（`UnifiedRecord.__post_init__` 会炸）。
      // 真跑到这里说明两边的形态清单脱了节，显示出来而不是静默丢弃。
      return <UnknownKind record={record} />;
  }
}

/** 分发那一支的兜底卡。单独成一个组件，是为了让取字这件事发生在组件里。 */
function UnknownKind({ record }: { record: WorkbenchRecord }) {
  const { t } = useTranslation();
  return (
    <SystemShell
      record={record}
      icon={<AlertTriangle size={12} className={ERR_TEXT} />}
      label={<span className={ERR_TEXT}>{t('workbench.record.unknownKind')}</span>}
      meta={String(record.kind)}
    />
  );
}

const RecordCard = memo(RecordCardInner);
RecordCard.displayName = 'RecordCard';

export default RecordCard;
