/**
 * useWorkbenchRecords — 会话工作台中栏的数据源，尾部优先的游标分页。
 *
 * 拉 `GET /api/workbench/sessions/{sid}/records`，三种取法各管一件事：
 *
 * 1. **打开会话取尾部。** `tail=true&limit=200` 取整场最后两百条——中栏要直接落在最新
 *    内容上，从头一页页翻到尾会把大会话整个塞进浏览器。
 * 2. **往上翻取更早。** `after=<窗口首条 seq 减一页>` 取当前窗口之前的一页，往顶部前插。
 * 3. **新内容取增量。** `after=<末条自己的 seq>` 连手头末条一起要回来，多的那一条当对照，
 *    其余按身份并进尾部。轮询与发话后的重拉都走这条路和尾部重取。
 *
 * `after` 是**本批第一条的 seq、闭区间起点**，不是绝对下标：会话每次重新解析时 seq 都是
 * 现排的，编号会变。所以起点取末条自己那一格而不是它的下一格——对照那一条还在，说明编号
 * 没动；换了人，说明这场重排过，手上这份的位置全部作废，从尾部重取。**不这么做就会丢内容**：
 * 每一轮结束引擎都会重写这场会话的花费账本，账本只留最后一份，前面那份一被丢掉，它后面所有
 * 内容的编号就整体往前挪一格，人紧接着说的那句话正好落回已经问过的号段，从此取不回来。
 *
 * **新内容主要靠 WebSocket 推**（服务端盯着会话文件，一动就把增量推过来），轮询是断连时
 * 的兜底。轮询的开关在「这场会话还活不活」：`live`（这一场现在有没有活着，开在 tmux 里，
 * 或 CoreAgent 那一场常驻进程还在——见 `useWorkbenchSessions.isSessionAlive`），或者刚刚
 * 有过动静（人刚发了话、推送或轮询刚取到新条目）——活的会话平时五秒取一次增量，安静十五
 * 分钟后自己停。**不活着的会话只在点开那一刻取一次**（主人 09-30 定），服务端也不盯它的
 * 文件；左栏状态「在跑」不再单独让它轮询。
 *
 * `live` 从前只等于「开在 tmux 里」，CoreAgent 于是永远被当成死的：两条通道一起失效，
 * 页面停在发出那句话的那一刻（2026-10-08 修）。**这个判据必须与 `_still_alive` 同源**，
 * 两边各写一份就会再一次只剩一半通道在工作。
 *
 * 节拍是**两档**的。刚按下发送那一分半钟走一秒一趟：发送那条接口要等整整一轮才返回（服务端
 * 把话投进 tmux 后一直轮询到这一轮说完，上限 180 秒），那段时间里页面手上没有任何别的
 * 消息来源。五秒一档在这一刻不够——人盯着屏幕等自己那句话落进流里，最坏要等满五秒才看到
 * 第一点动静，中间没有任何迹象说明话已经送出去了。
 *
 * 分页是硬要求不是礼貌——单条工具结果见过 7.2 万字符，一次拉整场大会话会打死浏览器。
 */

import { useCallback, useEffect, useRef, useState } from 'react';
import { getWebSocketClient, MessageType, type WebSocketMessage } from '../api/websocket';
import i18n from '@/i18n';
import { useSessionLedgerStore } from '@/stores/sessionLedgerStore';
import { splitAllLeadingBlocks } from '@/utils/asyncCallbackBlocks';

const API_BASE_URL = import.meta.env.VITE_API_URL || '';

/** 一页拉多少条。服务端上限 500，这里取默认的 200。 */
export const PAGE_SIZE = 200;

/** 前端会话记录 LRU 缓存上限（最多保留多少个会话的记录快照）。 */
export const RECORDS_CACHE_MAX_SESSIONS = 16;

export interface WorkbenchRecordsCacheEntry {
  records: WorkbenchRecord[];
  hasOlder: boolean;
  updatedAt: number;
}

const recordsCache = new Map<string, WorkbenchRecordsCacheEntry>();

function peekCachedRecords(sessionId: string): WorkbenchRecordsCacheEntry | undefined {
  const hit = recordsCache.get(sessionId);
  if (hit) return hit;
  // L1 统一会话状态层兜底：当模块级 LRU 未命中而对账引擎已预热记录切片时直接复用
  const ledgerEntry = useSessionLedgerStore.getState().sessionsById[sessionId];
  if (ledgerEntry?.records.loaded && ledgerEntry.records.items.length > 0) {
    return {
      records: ledgerEntry.records.items,
      hasOlder: (ledgerEntry.records.items[0]?.seq ?? 0) > 0,
      updatedAt: ledgerEntry.lastViewedAt,
    };
  }
  return undefined;
}

function getCachedRecords(sessionId: string): WorkbenchRecordsCacheEntry | undefined {
  const entry = recordsCache.get(sessionId);
  if (!entry) return peekCachedRecords(sessionId);
  recordsCache.delete(sessionId);
  recordsCache.set(sessionId, entry);
  return entry;
}

function setCachedRecords(
  sessionId: string,
  records: WorkbenchRecord[],
  hasOlder: boolean
): void {
  if (recordsCache.has(sessionId)) {
    recordsCache.delete(sessionId);
  }
  recordsCache.set(sessionId, {
    records,
    hasOlder,
    updatedAt: Date.now(),
  });
  while (recordsCache.size > RECORDS_CACHE_MAX_SESSIONS) {
    const oldestKey = recordsCache.keys().next().value;
    if (oldestKey === undefined) break;
    recordsCache.delete(oldestKey);
    // 同步驱逐 L1 统一状态层中对应会话的记录窗口，防止 LRU 淘汰后被 peekCachedRecords 复活（R2-01）
    useSessionLedgerStore.getState().evictRecordsWindow(oldestKey);
  }
  // 写通 L1 统一会话状态层（Gate 4 记录流通道切流）
  useSessionLedgerStore.getState().applyRecordsSnapshot(sessionId, records);
}

/** 清空前端会话记录模块级 LRU 缓存与 L1 统一账本缓存（供测试隔离使用）。 */
export function clearWorkbenchRecordsCache(): void {
  recordsCache.clear();
  useSessionLedgerStore.getState().reset();
}

function isAbortError(err: unknown): boolean {
  if (!err || typeof err !== 'object') return false;
  return (err as { name?: unknown }).name === 'AbortError';
}

/**
 * 首屏自动向前补页的目标最小可见对话条数与最大自动补取页数。
 *
 * 当尾部一页（200 条）绝大多数是工具调用、钩子注入或思考记录时，筛入 Talk 后可能只剩几条
 * 对话气泡，既撑不满视口也无法触发向上滚动加载。首取时若 `hasOlder=true` 且可见对话不足
 * `MIN_TALK_RECORDS`，自动向前补取旧页，最多连补 `MAX_BACKFILL_PAGES` 页。
 */
export const MIN_TALK_RECORDS = 40;
export const MAX_BACKFILL_PAGES = 10;

/** 活会话多久取一次增量。 */
export const POLL_INTERVAL_MS = 5_000;

/**
 * 刚发完话那一阵多久取一次增量。
 *
 * 五秒的节拍在「一直开着看」时是够的，在「刚按下发送」那一刻不够：人盯着屏幕等自己那句
 * 话落进流里，最坏要等满五秒才看到第一点动静，中间没有任何迹象说明话已经送出去了。
 * WebSocket 通着的时候这条路根本用不上，它是断连时的兜底。
 */
export const FAST_POLL_INTERVAL_MS = 1_000;

/** 发完话之后，快节拍维持多久。跟服务端那次投喂的超时（180 秒）同一量级。 */
export const FAST_POLL_WINDOW_MS = 90_000;

/** 最后一次动静过后，多久还当这场会话是活的。 */
export const HOT_WINDOW_MS = 15 * 60_000;

/**
 * 点开时一条记录都没取到，之后还接着问多久。
 *
 * 刚建的那一场档案还没落地，第一取必定是空的，启动面板要等它的第一批记录才撤；而 tmux
 * 清单认出它要再等一轮左栏刷新（15 秒），不开在 tmux 里的那一家（CoreAgent）根本等不到。
 * 真正空的老会话问满这一阵就停，不一直轮询下去。
 */
export const EMPTY_WAIT_MS = 2 * 60_000;

/**
 * 发完话之后，最多等多久还认为"在等 agent 开口"。
 *
 * 到点还没等到就把提示撤掉——挂着一句永远不消失的"在等"，比不提示还糟：人分不出是
 * agent 在想，还是这条通道早就断了。
 */
export const AWAIT_REPLY_CEILING_MS = 180_000;

/**
 * 点了发送之后，那句话在成为新一轮之前会经过的两档。
 *
 * - `sent`（已发送）：请求出了门，会话记录里还找不到它。**这一档撤不回**——话已经交给
 *   服务端了，所以它不该继续待在输入框里装作还没发。
 * - `queued`（已入队列）：它已经进了这场会话，但 agent 那一轮还在跑，引擎把它挂在队列
 *   上，还没轮到它成为 prompt。
 *
 * 成为真正的一轮之后（用户发言落盘，或那张插话卡的下场从"还在队列里"变成"已并入"
 * 「已发出」）它就退出这个清单——那时它在记录流里有自己的位置，不需要信封替它站着。
 * 插话队列里出现它的入队行也算：那一行在记录流里写着原文与下场，「对话」档也摆它。
 */
export type OutboundState = 'sent' | 'queued';

/** 一条已经点了发送、但还没成为新一轮的消息。信封区照着它画。 */
export interface OutboundMessage {
  id: string;
  /** 投出去的原文（已 trim）。纯附件时为空串。 */
  text: string;
  /** 随它一起发的图片加文档共几个。 */
  attachments: number;
  /** 随它一起点名的 skill（名字）。气泡上画成引用。 */
  skills?: string[];
  /** 点发送那一刻。用来跟记录的时刻比对，也用来判它是不是等太久了。 */
  at: number;
  state: OutboundState;
}

/**
 * 一句话从发出到答完走过的几步。界面上同一串步骤名在三处出现：输入框上方的气泡、
 * 记录流里那句话下面、以及决定卡片发出的答复。
 *
 * | 发出时 agent | 步骤链 |
 * |---|---|
 * | 闲着 | on_its_way › in_the_session › picked_up › answered |
 * | 正忙（插话） | on_its_way › queued › folded_in › answered |
 * | 发送失败 | on_its_way › failed |
 *
 * **只记已经发生的。** 没发生的步骤在 `steps` 里没有键，界面也就不画它——工作台的全域
 * 禁令：不预告还没发生的步骤。
 */
export type SendStep =
  | 'on_its_way'
  | 'in_the_session'
  | 'queued'
  | 'picked_up'
  | 'folded_in'
  | 'answered'
  | 'failed';

export interface SendTrail {
  /** 与信封同一个编号（`out-<ts>-<n>`）。 */
  id: string;
  text: string;
  attachments: number;
  /** 落进记录流后对应的那条记录；插话先是入队那一行，插话卡落盘后换成插话卡。 */
  recordId: string | null;
  /** 发出时 agent 正忙，它成了插话。 */
  midTurn: boolean;
  /** 每一步发生的毫秒时刻，只记发生过的。 */
  steps: Partial<Record<SendStep, number>>;
  /** 纯附件那一路认不出落地、等满上限被撤掉的。界面不再画它。 */
  expired?: boolean;
}

/** 判断记录是否属于外部生命周期协调器/人工叫停写入的中止通知。 */
export function isLifecycleStopRecord(r: WorkbenchRecord): boolean {
  if (r.kind === 'context.inject' && r.payload.channel === 'lifecycle-stop') {
    return true;
  }
  if (
    r.kind === 'error' &&
    r.payload.code === 'informational' &&
    typeof r.payload.message === 'string' &&
    r.payload.message.includes('停下')
  ) {
    return true;
  }
  return false;
}

/** 这份进度走完了没有：答完或没发出去都算。 */
export function trailSettled(trail: SendTrail): boolean {
  return trail.steps.answered !== undefined || trail.steps.failed !== undefined;
}

/**
 * 按手头这批记录，把每份进度往前推一步（或几步）。**纯函数**，一份都没变就原样返回。
 *
 * 判据全取现有信号：成为用户发言即「In the session」、认出插话卡或入队行还在排即
 * 「Queued」、插话下场变成已并入或已发出即「Folded in」、它之后出现第一条 agent 动静即
 * 「Picked up」、见到本地命令的输出即「Answered」（斜杠命令不惊动模型）。
 */
export function advanceTrails(trails: SendTrail[], records: WorkbenchRecord[]): SendTrail[] {
  if (!trails.length || !records.length) return trails;
  let changed = false;
  const outcomes = queueOutcomes(records);
  const next = trails.map((trail) => {
    if (trailSettled(trail) || trail.expired) return trail;
    const msg: OutboundMessage = {
      id: trail.id,
      text: trail.text,
      attachments: trail.attachments,
      at: trail.steps.on_its_way ?? 0,
      state: 'sent',
    };
    const steps = { ...trail.steps };
    let recordId = trail.recordId;
    let midTurn = trail.midTurn;
    let landedAt: number | null = null;
    for (const r of records) {
      const landing = landingOf(r, msg);
      if (!landing) continue;
      if (landing === 'say') {
        steps.in_the_session ??= r.ts || Date.now();
        recordId = r.id;
        landedAt = r.ts;
        break;
      }
      // 插话：入队行或插话卡。插话卡落盘时优先认它——那才是它在对话里的位置。
      midTurn = true;
      steps.queued ??= r.ts || Date.now();
      const isCard = r.kind === 'context.inject';
      if (isCard || recordId === null) recordId = r.id;
      const outcome = isCard
        ? String(r.payload.queue_state ?? 'pending')
        : outcomes.get(r.id) ?? 'pending';
      if (outcome === 'absorbed' || outcome === 'submitted') {
        steps.folded_in ??= Date.now();
      }
      landedAt ??= r.ts;
    }
    const floor =
      (landedAt ?? steps.in_the_session ?? steps.queued ?? (trail.steps.on_its_way ?? 0)) - 1_000;
    if (!midTurn && steps.in_the_session !== undefined && steps.picked_up === undefined) {
      for (const r of records) {
        if (r.ts < floor) continue;
        if (AGENT_ACTIVITY.has(r.kind) && !isLifecycleStopRecord(r)) {
          steps.picked_up = r.ts || Date.now();
          break;
        }
        // 斜杠命令跑在本机，不惊动模型：命令自己打印的那段就是回执
        if (r.kind === 'context.inject' && r.payload.channel === 'local-command-output') {
          steps.answered = r.ts || Date.now();
          break;
        }
      }
    }
    if (
      steps.answered === undefined &&
      steps.failed === undefined &&
      (steps.in_the_session !== undefined || steps.queued !== undefined)
    ) {
      for (const r of records) {
        if (r.ts < floor) continue;
        if (isLifecycleStopRecord(r) || r.kind === 'interrupt') {
          steps.answered = r.ts || Date.now();
          break;
        }
      }
    }
    const same =
      recordId === trail.recordId &&
      midTurn === trail.midTurn &&
      Object.keys(steps).length === Object.keys(trail.steps).length;
    if (same) return trail;
    changed = true;
    return { ...trail, steps, recordId, midTurn };
  });
  return changed ? next : trails;
}

/**
 * 这条记录是不是那条消息的落地形态，以及落成了哪一种。
 *
 * `drained` 泛指"它已经在记录流里有自己的位置了"：成为一轮、插话卡已并入或已发出，
 * 以及插话队列里出现了它的入队行。
 */
type Landing = 'say' | 'queued' | 'drained';

/**
 * 比对前把空白抹平：档案里那份带着换行与缩进，人打的那份没有。
 *
 * 点名了 skill 的那句话，档案里开头是服务端嵌进去的整篇 skill（`<must-use-skill>` 那几段），
 * 人打的那一句接在后面。先把那几段摘掉，比的才是人打的话。
 */
function flatten(text: string): string {
  return splitAllLeadingBlocks(text).text.replace(/\s+/g, ' ').trim();
}

/**
 * 斜杠命令落进档案时不是原样，认不出这层壳，那句话就永远等不到落地。
 *
 * 人在输入框里打的是 `/goal 把 webUI 的日历挪到底部`，写进会话档案的却是三段标签：
 * 命令名、命令说明、参数。两份字面上毫无关系，于是信封一直停在"已发送"那一档，直到
 * 等满上限才自己撤掉——人看见 agent 明明已经在干活了，输入区上方那句话却还挂着说没进去。
 *
 * 拆壳现在归数据层做：那三段标签在翻译时就已经拆开，命令落 `command`、参数落 `text`。
 * 这里把两半拼回人打的那一句。**档案里的原样包装仍要认**——它是给旧记录留的退路，那些
 * 早已翻译好并缓存下来的记录里，正文还是带标签的那一份。
 */
function unwrapCommandEcho(record: WorkbenchRecord, text: string): string | null {
  const command = typeof record.payload.command === 'string' ? record.payload.command : '';
  if (command) return flatten(`${command} ${text}`);
  const name = text.match(/<command-name>([\s\S]*?)<\/command-name>/);
  if (!name) return null;
  const args = text.match(/<command-args>([\s\S]*?)<\/command-args>/);
  return flatten(`${name[1]} ${args?.[1] ?? ''}`);
}

/** 插话队列那一行做了什么、带着哪句话。不是那一类记录返回 null。 */
export function queueOpOf(r: WorkbenchRecord): { op: string; content: string } | null {
  if (r.kind !== 'session.state' || r.payload.field !== 'queue-operation') return null;
  const op = typeof r.payload.operation === 'string' ? r.payload.operation : '';
  if (op) {
    const content = typeof r.payload.content === 'string' ? r.payload.content : '';
    return { op, content: content.trim() };
  }
  // 早先翻好的记录只有 `to` 那一句（"动作 原文"），从那里拆回来。
  const to = typeof r.payload.to === 'string' ? r.payload.to : '';
  const cut = to.indexOf(' ');
  return cut < 0 ? { op: to, content: '' } : { op: to.slice(0, cut), content: to.slice(cut + 1).trim() };
}

/** 入队的那句话后来怎么了。三种下场与插话卡同名。 */
export type QueueOutcome = 'pending' | 'absorbed' | 'submitted';

/**
 * 按手头这批记录推每一句入队的话走到了哪。键是入队那一行的记录编号。
 *
 * **不能用服务端翻译时写下的下场。** 入队那一行在 agent 还忙着的时候就推过来了，那一刻
 * 它的下场只能是"还在队列里"；后来被并入或发出，服务端整份重翻，可页面按编号去重，已经
 * 拿在手上的那一行不会被换掉。所以下场每次都从后面跟着的出队、移除两类行重新推一遍。
 *
 * 规则与服务端推插话卡下场的那一套一致：移除带原文，按原文摘（已并入）；出队不带原文，
 * 按先进先出弹队首（作为独立一轮发出）。
 */
export function queueOutcomes(records: WorkbenchRecord[]): Map<string, QueueOutcome> {
  const out = new Map<string, QueueOutcome>();
  const waiting: { id: string; content: string }[] = [];
  for (const r of records) {
    const q = queueOpOf(r);
    if (!q) continue;
    if (q.op === 'enqueue') {
      waiting.push({ id: r.id, content: q.content });
      out.set(r.id, 'pending');
    } else if (q.op === 'remove') {
      const at = q.content ? waiting.findIndex((w) => w.content === q.content) : 0;
      if (at >= 0 && waiting[at]) {
        out.set(waiting[at].id, 'absorbed');
        waiting.splice(at, 1);
      }
    } else if (q.op === 'dequeue') {
      const head = waiting.shift();
      if (head) out.set(head.id, 'submitted');
    }
  }
  return out;
}

/**
 * 拿一条记录对一条待落地的消息。对不上返回 null。
 *
 * 纯附件（`text` 为空）那一路只能按时刻认：正文是服务端替它写的（"请查看以下附件。"
 * 加一串落盘路径），前端手上没有那份原文，比对无从下手。
 */
function landingOf(r: WorkbenchRecord, msg: OutboundMessage): Landing | null {
  if (r.ts < msg.at - 1_000) return null;
  const mine = flatten(msg.text);
  if (r.kind === 'user.say') {
    if (!mine) return 'say';
    const text = typeof r.payload.text === 'string' ? r.payload.text : '';
    // 比的是"含不含"，不是"是不是开头"。两种不一致都在实际发生：附件路径由服务端往后
    // 接；上一次投喂滞留在输入框时，服务端把新旧两段拼成一条发言，界面手上这句话就落在
    // 正文中间而不是开头（2026-10-12 实测：落盘成了四段，后一句怎么等都认不出）。
    // 时间窗在上面已经限死（只认发送前后一秒内的记录），放宽到"含"认不到更早的旧话。
    if (flatten(text).includes(mine)) return 'say';
    const unwrapped = unwrapCommandEcho(r, text);
    return unwrapped && unwrapped.includes(mine) ? 'say' : null;
  }
  if (r.kind === 'context.inject' && r.payload.channel === 'queued_command') {
    const body = typeof r.payload.body === 'string' ? r.payload.body : '';
    // 带附件的插话，卡上的原文同样被服务端接上了图片路径，所以也按"含不含"比。
    if (mine && !flatten(body).includes(mine)) return null;
    // 插话卡自己带着下场：还在队列里的才算"已入队列"，已并入或已发出的那一轮已经开始，
    // 信封该退场了。
    return r.payload.queue_state === 'pending' ? 'queued' : 'drained';
  }
  // agent 正忙时，那句话最早的痕迹是插话队列里的入队那一行，插话卡要等它被并入或发出
  // 才落盘——中间可能隔一分钟。入队行一出现，那句话就已经在这场会话里了：它由记录流里
  // 那一行接着站（原文与下场都写在那儿），信封退场。
  const q = queueOpOf(r);
  if (q && q.op === 'enqueue') {
    if (mine && !flatten(q.content).includes(mine)) return null;
    return 'drained';
  }
  return null;
}

/** 这条消息在当前这批记录里落到哪一档。终局（成为一轮）优先于"还在队列里"。 */
function landingIn(records: WorkbenchRecord[], msg: OutboundMessage): Landing | null {
  let seen: Landing | null = null;
  for (const r of records) {
    const landing = landingOf(r, msg);
    if (landing === 'say' || landing === 'drained') return landing;
    if (landing) seen = landing;
  }
  return seen;
}

/** 这几种形态出现，就算 agent 真的开口了。用户自己那句话不算。 */
export const AGENT_ACTIVITY: ReadonlySet<RecordKind> = new Set<RecordKind>([
  'agent.say',
  'agent.think',
  'tool.call',
  'tool.result',
  'subagent.dispatch',
  'error',
]);

/**
 * 判断一条记录在「对话（Talk）」镜头下是否作为独立可见的对话气泡渲染。
 *
 * `agent.think` 在 Talk 镜头下会被折叠进响应前的 `{num}次工具调用 · {num}次thinking`
 * 聚合行，不单独画成对话气泡，因此不计入可见对话气泡数。
 */
export function isTalkRecord(record: WorkbenchRecord): boolean {
  if (record.kind === 'user.say' || record.kind === 'agent.say') {
    return true;
  }
  if (record.kind === 'context.inject') {
    return (
      record.payload.channel === 'queued_command' ||
      record.payload.source === 'task-notification'
    );
  }
  const q = queueOpOf(record);
  if (
    q?.op === 'enqueue' &&
    record.payload.queue_state === 'pending' &&
    !q.content.startsWith('<task-notification>')
  ) {
    return true;
  }
  return false;
}

/** 统计一批记录在解析入队状态后包含多少条独立可见的 Talk 对话记录。 */
export function countTalkRecords(records: WorkbenchRecord[]): number {
  const outcomes = queueOutcomes(records);
  let count = 0;
  for (const r of records) {
    const state = outcomes.get(r.id);
    const effective =
      state && r.payload.queue_state !== state
        ? { ...r, payload: { ...r.payload, queue_state: state } }
        : r;
    if (isTalkRecord(effective)) count += 1;
  }
  return count;
}

/** 十六种形态。身份由形态直接表达，统一记录不设发言人字段。 */
export type RecordKind =
  | 'user.say'
  | 'agent.say'
  | 'agent.think'
  | 'tool.call'
  | 'tool.result'
  | 'subagent.dispatch'
  | 'context.inject'
  | 'media.attach'
  | 'todo.snapshot'
  | 'permission.outcome'
  | 'error'
  | 'interrupt'
  | 'context.compact'
  | 'session.state'
  | 'call.envelope'
  | 'usage.tick';

export const RECORD_KINDS: RecordKind[] = [
  'user.say',
  'agent.say',
  'agent.think',
  'tool.call',
  'tool.result',
  'subagent.dispatch',
  'context.inject',
  'media.attach',
  'todo.snapshot',
  'permission.outcome',
  'error',
  'interrupt',
  'context.compact',
  'session.state',
  'call.envelope',
  'usage.tick',
];

/** 截断三态。不是布尔——两家都有「看着完整其实不完整」的情况。 */
export type TruncationState = 'none' | 'clipped' | 'offloaded';

/** 一条统一记录 = 中栏的一张卡片。字段与 `unified_record.UnifiedRecord` 逐字对齐。 */
export interface WorkbenchRecord {
  id: string;
  session_id: string;
  /** 同一次模型回复的分组键。用户输入类为 null。**这个值永不显示给人看。** */
  group_id: string | null;
  seq: number;
  /** 毫秒时间戳。只用于显示，不参与排序。 */
  ts: number;
  kind: RecordKind;
  agent_path: string[];
  payload: Record<string, unknown>;
  raw_available: boolean;
}

export interface WorkbenchRecordsState {
  records: WorkbenchRecord[];
  /**
   * 手上这批记录是替哪一场取回来的；手上没有记录时为 null。
   *
   * 中栏换会话的那一次渲染里，`records` 还是上一场的——清空要等下一拍。只看条数的人会把
   * 上一场的记录当成新这一场的：新建会话的启动卡就这样一挂上就被撤掉，人根本看不见它。
   */
  recordsSessionId: string | null;
  /**
   * 初次装载或整流重取中。**换到一场会话起，一直举到这一场的首取落定为止**（取到了、取到
   * 空的、报了错都算落定）——从前只看请求在不在飞，而上一场慢请求还没回来时新这一场的
   * 首取会被闸挡掉，中栏就停在「这场会话没有内容」，人以为它是空的。
   */
  loading: boolean;
  /** 顶部前插旧页中。与 loading 分开——往上翻不该把整栏打回装载态。 */
  loadingOlder: boolean;
  /** 当前窗口之上还有没有更早的记录。 */
  hasOlder: boolean;
  error: string | null;
  /** 取当前窗口之前的一页，往顶部前插。 */
  loadOlder: () => Promise<void>;
  /** 重取尾部一页。发完话调它，让自己刚说的话立刻落进流里。 */
  reload: () => Promise<void>;
  /**
   * 刚投了一句话进去，还没见 agent 有任何动静。
   *
   * 从按下发送到第一条新记录落盘，中间隔着一次 tmux 投喂加一轮冷启动，短则一两秒长则
   * 十几秒。这段空窗里界面上一个字都不变，人只能猜"是没发出去还是它在想"。这个标志
   * 就是给那句"在等"用的。
   */
  awaitingAgent: boolean;
  /**
   * 已经点了发送、还没成为新一轮的那些消息，按投出去的先后排。
   *
   * 输入区拿它画信封：`sent` 是"已发送、还没进这场会话"，`queued` 是"已经进来了、
   * 正排在队列上"。输入框在点发送那一刻就交还给人，这份清单是那句话此后唯一的去处——
   * 没有它，人只会以为自己那句话卡住了没发出去。
   */
  outbound: OutboundMessage[];
  /**
   * 告诉记录流「刚发出去一句」：进快节拍、举起"在等 agent 开口"、给它开一个信封。
   *
   * 返回那个信封的编号。发失败时把编号交回 `clearSent`，撤掉的就只是这一单。
   */
  markSent: (text: string, attachments?: number, skills?: string[]) => string;
  /**
   * 那句话**确实落进这场会话**的时刻（毫秒，没送达时为 null）。
   *
   * 发送那条接口要等整整一轮才返回（上限 180 秒），可"话送到了没有"这件事早在几秒内
   * 就有答案了——它会以一条记录的形式出现在流里。输入区靠这个时刻放行：清空输入框、
   * 把按钮从"发送中"放回去。挂在接口返回上的话，人明明看见自己的话已经在流里了，
   * 输入框却还塞着同一段字、按钮还转着圈，只能切走再切回来才恢复。
   */
  deliveredAt: number | null;
  /**
   * 那句话根本没发出去：撤掉"在等"，并把它的信封收走。
   *
   * 给了编号就只收那一个信封，不给就全收——挂着一个永远送不到的信封，比不提示还糟。
   */
  clearSent: (id?: string) => void;
  /**
   * 服务端说这一单是排队投进去的：信封换成「排队中」。
   *
   * 那一场正忙，这句话要等当前这一步结束才被读到。见 `useSendToSession` 的 `onQueued`。
   */
  markQueued: (id?: string) => void;
  /**
   * 那一单的发送接口回来了，把它的信封收掉。
   *
   * 那条接口一直等到**这一轮说完**才返回，所以它一回来，那句话必定早就进了这场会话——
   * 认不认得出它在流里长什么样，都不该再替它站着。这是比对之外的第二道保险：记录的形状
   * 将来还会变（斜杠命令就变过一次），比对总有认不出的那天，而这一条不依赖任何形状。
   *
   * **排队投进去的那一单除外**：那条路当场就返回，话还在队里等着被读到。信封留给记录流
   * 去收——那句话落进流里的那一刻它才退场。
   */
  settleSent: (id?: string) => void;
  /**
   * 本页、本次打开期间发出的每一句话走到哪一步了（见 `SendTrail`）。换会话清空；
   * 刷新页面也就没了——进度只属于这一次打开，历史记录里的「You said」不带进度。
   */
  trails: SendTrail[];
}

/**
 * 实时推送来的这一批，怎么并进手头这一窗。
 *
 * 三条：
 *
 * 1. **见过的按身份丢掉。** 同一条记录被重推是常态——服务端每次文件变动都整份重翻。
 * 2. **比手头这一窗头一条还早的一律丢掉。** 那不是新内容，是历史。页面手上只有尾部一页，
 *    窗外的记录接进来只能接在末尾，于是一段很早的对话被摆在最新内容前面，时间戳差出几个
 *    小时——这正是 2026-09-12 那天人看到的症状。窗外的历史该由往上翻那条路取回来，
 *    NEVER 从推送这条路进。
 * 3. **剩下的按序号落位，不是一律追加。** 引擎重写一条记录会让它后面的整体往前挪一格，
 *    新写下来的那句话因此可能落在窗内某个位置上；追加到末尾就把顺序搞乱了。同一个序号上
 *    新来的排在手头那条之后——挪位意味着它物理上更晚。
 *
 * 手上一条都没有时照收：那是新开的一场，它的档案本来就只有几行，这时候推送是唯一的内容来源。
 */
export function mergePushed(
  prev: WorkbenchRecord[],
  batch: WorkbenchRecord[]
): WorkbenchRecord[] {
  const held = new Set(prev.map((r) => r.id));
  const windowStart = prev.length ? prev[0].seq : Number.NEGATIVE_INFINITY;
  const fresh = batch
    .filter((r) => !held.has(r.id) && r.seq >= windowStart)
    .sort((a, b) => a.seq - b.seq);
  if (!fresh.length) return prev;
  const tail = prev.length ? prev[prev.length - 1].seq : Number.NEGATIVE_INFINITY;
  // 尾部追加是常态（新内容的序号都不小于手头末条），这一路一条都不搬。
  if (fresh[0].seq >= tail) return [...prev, ...fresh];
  const merged: WorkbenchRecord[] = [];
  let i = 0;
  for (const r of prev) {
    while (i < fresh.length && fresh[i].seq < r.seq) merged.push(fresh[i++]);
    merged.push(r);
  }
  while (i < fresh.length) merged.push(fresh[i++]);
  return merged;
}

export async function fetchWorkbenchRecords(
  sessionId: string,
  opts: { after?: number; limit?: number; tail?: boolean; signal?: AbortSignal } = {}
): Promise<WorkbenchRecord[]> {
  const { after = 0, limit = PAGE_SIZE, tail = false, signal } = opts;
  const query = tail
    ? `tail=true&limit=${limit}`
    : `after=${after}&limit=${limit}`;
  const res = await fetch(
    `${API_BASE_URL}/api/workbench/sessions/${encodeURIComponent(sessionId)}/records?${query}`,
    signal ? { signal } : undefined
  );
  if (!res.ok) {
    throw new Error(i18n.t('workbench.errors.recordsFetchFailed', { status: res.status }));
  }
  return (await res.json()) as WorkbenchRecord[];
}

/**
 * 取单条记录的原文。
 *
 * **报错类恒被服务端拒（403）**，界面这一层也不给挂入口——两道都要有。这个函数只被
 * 工具结果那条路调用。
 */
export async function fetchWorkbenchRaw(
  sessionId: string,
  recordId: string
): Promise<unknown> {
  const res = await fetch(
    `${API_BASE_URL}/api/workbench/records/${encodeURIComponent(recordId)}/raw` +
      `?session_id=${encodeURIComponent(sessionId)}`
  );
  if (!res.ok) {
    throw new Error(i18n.t('workbench.errors.rawWithheld', { status: res.status }));
  }
  return res.json();
}

export function useWorkbenchRecords(
  sessionId: string | null,
  opts: { live?: boolean } = {}
): WorkbenchRecordsState {
  const { live = false } = opts;
  const initialCache = sessionId ? peekCachedRecords(sessionId) : undefined;
  const [prevSessionId, setPrevSessionId] = useState<string | null>(sessionId);
  const [records, setRecords] = useState<WorkbenchRecord[]>(() => initialCache?.records ?? []);
  const [recordsSessionId, setRecordsSessionId] = useState<string | null>(() =>
    initialCache && initialCache.records.length ? sessionId : null
  );
  const [loading, setLoading] = useState(false);
  const [loadingOlder, setLoadingOlder] = useState(false);
  const [hasOlder, setHasOlder] = useState(() => initialCache?.hasOlder ?? false);
  const [error, setError] = useState<string | null>(null);

  // 同一方向的两次加载不许叠在一起：滚动与轮询触发得都很密，不闸住会重复插入。
  // 取新内容这道闸记的是**替哪一场在取**：上一场的慢请求还没回来时，新这一场照样要取，
  // 只记真假的话，换过去的那一取会被上一场挡回去，中栏一片空白。
  const inflightNewer = useRef<string | null>(null);
  const inflightOlder = useRef<string | null>(null);
  // 换会话时把旧请求的返回丢掉，否则慢的那个后到，会把新会话的流覆盖掉。
  const activeSession = useRef<string | null>(sessionId);
  // 切会话或组件卸载时中止旧会话在飞请求，释放浏览器并发连接与服务端线程。
  const abortControllerRef = useRef<AbortController | null>(null);
  // 记录流的实时镜像，给轮询与前插读——在 setState 的回调里反读 state 是绕路，不如直接照镜子。
  const recordsRef = useRef<WorkbenchRecord[]>(initialCache?.records ?? []);
  const hasOlderRef = useRef<boolean>(initialCache?.hasOlder ?? false);
  // 还活不活：最后一次真的取到新条目、或刚刚重拉过的时刻。轮询据此自己熄火。
  const hotUntil = useRef(0);
  // live 是外部给的（这一场还活不活，见 `useWorkbenchSessions.isSessionAlive`），hotUntil
  // 是内部长出来的，取增量时两个都看。
  const liveRef = useRef(live);
  liveRef.current = live;
  // 刚发完话的快节拍窗口。WebSocket 通着时用不上，断连时它是唯一的兜底。
  const fastUntil = useRef(0);
  // 换节拍要把在飞的那个定时器一起换掉，否则"刚按下发送"还要先等满上一档的五秒。
  // 这个数字只用来重启轮询那个效应，本身不参与任何显示。
  const [pace, setPace] = useState(0);
  // 那句话是什么时候投出去的。等到 agent 真有动静、或者等满上限就清掉。
  const [awaitingSince, setAwaitingSince] = useState<number | null>(null);
  // 已发出、还没成为新一轮的那些消息。输入区照着它画信封。
  const [outbound, setOutbound] = useState<OutboundMessage[]>([]);
  // 信封编号用单调自增：同一毫秒连发两条不会撞。
  const outboundSeq = useRef(0);
  const [deliveredAt, setDeliveredAt] = useState<number | null>(null);
  const [trails, setTrails] = useState<SendTrail[]>([]);
  // 哪一场的首取已经落定。与当前这一场对不上，就还在装载。
  const [settledFor, setSettledFor] = useState<string | null>(() =>
    initialCache ? sessionId : null
  );

  // 切换 sessionId 时在当帧同步对齐缓存（或清空），避免渲染出一帧旧会话内容或 loading 闪烁。
  if (sessionId !== prevSessionId) {
    setPrevSessionId(sessionId);
    const cached = sessionId ? peekCachedRecords(sessionId) : undefined;
    if (cached) {
      setRecords(cached.records);
      setRecordsSessionId(cached.records.length ? sessionId : null);
      setHasOlder(cached.hasOlder);
      setLoading(false);
      setLoadingOlder(false);
      setSettledFor(sessionId);
    } else {
      setRecords([]);
      setRecordsSessionId(null);
      setHasOlder(false);
      setLoading(false);
      setLoadingOlder(false);
    }
    setError(null);
    setAwaitingSince(null);
    setDeliveredAt(null);
    setOutbound([]);
    setTrails([]);
  }

  const backfillOlderPages = useCallback(async (sid: string, signal?: AbortSignal) => {
    if (inflightOlder.current === sid) return;
    inflightOlder.current = sid;
    if (activeSession.current === sid) setLoadingOlder(true);
    try {
      let backfillPages = 0;
      while (backfillPages < MAX_BACKFILL_PAGES) {
        if (activeSession.current !== sid || signal?.aborted) return;
        const current = recordsRef.current;
        if (
          !current.length ||
          current[0].seq <= 0 ||
          countTalkRecords(current) >= MIN_TALK_RECORDS
        ) {
          break;
        }
        const firstSeq = current[0].seq;
        const start = Math.max(0, firstSeq - PAGE_SIZE);
        const count = firstSeq - start;
        if (count <= 0) break;

        const olderBatch = await fetchWorkbenchRecords(sid, {
          after: start,
          limit: count,
          signal,
        });
        if (activeSession.current !== sid || signal?.aborted) return;

        const latest = recordsRef.current;
        const ceiling = latest.length ? latest[0].seq : Number.POSITIVE_INFINITY;
        const older = olderBatch.filter((r) => r.seq < ceiling);
        if (!older.length) {
          hasOlderRef.current = false;
          setHasOlder(false);
          setCachedRecords(sid, latest, false);
          break;
        }

        const nextSnapshot = [...older, ...latest];
        const nextHasOlder = nextSnapshot[0].seq > 0;
        recordsRef.current = nextSnapshot;
        hasOlderRef.current = nextHasOlder;
        setCachedRecords(sid, nextSnapshot, nextHasOlder);
        setRecords((prev) => {
          const prevCeiling = prev.length ? prev[0].seq : Number.POSITIVE_INFINITY;
          const prevOlder = olderBatch.filter((r) => r.seq < prevCeiling);
          if (!prevOlder.length) return prev;
          const merged = [...prevOlder, ...prev];
          recordsRef.current = merged;
          setCachedRecords(sid, merged, nextHasOlder);
          return merged;
        });
        setHasOlder(nextHasOlder);
        backfillPages += 1;
      }
    } catch (e) {
      if (isAbortError(e) || signal?.aborted || activeSession.current !== sid) return;
    } finally {
      if (inflightOlder.current === sid) inflightOlder.current = null;
      if (activeSession.current === sid) setLoadingOlder(false);
    }
  }, []);

  const loadTail = useCallback(
    async (sid: string, options: { silent?: boolean; signal?: AbortSignal } = {}) => {
      if (inflightNewer.current === sid) return;
      const { silent = false, signal = abortControllerRef.current?.signal } = options;
      inflightNewer.current = sid;
      if (!silent) {
        setLoading(true);
        setError(null);
      }
      let shouldBackfill = false;
      try {
        const firstBatch = await fetchWorkbenchRecords(sid, {
          tail: true,
          limit: PAGE_SIZE,
          signal,
        });
        if (activeSession.current !== sid || signal?.aborted) return;
        const nextHasOlder = firstBatch.length > 0 && firstBatch[0].seq > 0;
        recordsRef.current = firstBatch;
        hasOlderRef.current = nextHasOlder;
        setRecords(firstBatch);
        setRecordsSessionId(firstBatch.length ? sid : null);
        setHasOlder(nextHasOlder);
        setCachedRecords(sid, firstBatch, nextHasOlder);
        if (!firstBatch.length) {
          hotUntil.current = Math.max(hotUntil.current, Date.now() + EMPTY_WAIT_MS);
        }
        shouldBackfill =
          firstBatch.length > 0 &&
          nextHasOlder &&
          countTalkRecords(firstBatch) < MIN_TALK_RECORDS;
      } catch (e) {
        if (isAbortError(e) || signal?.aborted || activeSession.current !== sid) return;
        if (!silent) {
          setError(e instanceof Error ? e.message : String(e));
          setHasOlder(false);
          hasOlderRef.current = false;
        }
      } finally {
        if (inflightNewer.current === sid) inflightNewer.current = null;
        if (activeSession.current === sid && !signal?.aborted) {
          setLoading(false);
          setSettledFor(sid);
        }
      }

      if (shouldBackfill && activeSession.current === sid && !signal?.aborted) {
        void backfillOlderPages(sid, signal);
      }
    },
    [backfillOlderPages]
  );

  /**
   * 手上一条记录都没有时，改成重取尾部。
   *
   * 取增量要拿手头末条的位置当起点，一条都没有就无从下手。**刚建的那一场必定经过这个
   * 状态**：中栏在点完创建那一刻就切了过去，而那时这场会话的档案还没写下第一笔——第一
   * 次取尾部取了个空，此后每一趟取增量都因为没有起点而空手而回，中栏就一直空着，人只能
   * 切去别的会话再切回来，靠换会话那一次整个重取才看得见内容。
   *
   * 服务端那侧卡在同一个点上：实时推送是在取记录时顺带登记的，档案还不存在时登记不上，
   * 于是后来写下的内容也没有人推过来。所以空手这一趟改成重取尾部，一举两得——内容取回
   * 来了，实时推送也顺势登记上了。
   *
   * 不碰装载态：这条路是轮询走的，每隔几秒把中栏打回"加载中"会让整栏一直闪。
   */
  const pickUpTail = useCallback(async (sid: string): Promise<number> => {
    if (inflightNewer.current === sid) return 0;
    const signal = abortControllerRef.current?.signal;
    inflightNewer.current = sid;
    try {
      const batch = await fetchWorkbenchRecords(sid, { tail: true, limit: PAGE_SIZE, signal });
      if (activeSession.current !== sid || signal?.aborted || !batch.length) return 0;
      const nextHasOlder = batch[0].seq > 0;
      recordsRef.current = batch;
      hasOlderRef.current = nextHasOlder;
      setRecords(batch);
      setRecordsSessionId(sid);
      setHasOlder(nextHasOlder);
      setCachedRecords(sid, batch, nextHasOlder);
      hotUntil.current = Date.now() + HOT_WINDOW_MS;
      return batch.length;
    } catch {
      // 跟取增量一样：取不到不打断看记录的人，下一趟再试。
      return 0;
    } finally {
      if (inflightNewer.current === sid) inflightNewer.current = null;
    }
  }, []);

  /**
   * 取比手头末条更新的记录，往尾部追加。返回新取到几条——轮询靠它续命。
   *
   * **起点取手头末条自己那一格，不是它的下一格。** 序号不是地址：整场记录每次都是重新
   * 编号的，而每一轮结束引擎都会重写这场会话的花费账本，账本只留最后一份——前面那份一
   * 被丢掉，它后面所有内容的编号就整体往前挪一格。于是人刚发出去的那句话会落回轮询已经
   * 问过的号段，这一趟空手而归：话进去了，中栏却看不见它，输入区那个信封就一直挂着说没
   * 发出去（实时推送那条路认的是记录身份，所以推送通着的时候一切正常——症状因此时有时无）。
   *
   * 多要回来的这一条是对照：它还是原来那条，说明编号没动，后面的按身份并进去；换了人或
   * 者那一格整个没了，说明这场重排过，手上这份的位置全部作废，只能整段重取。
   */
  const appendNewer = useCallback(async (sid: string): Promise<number> => {
    if (inflightNewer.current === sid) return 0;
    const last = recordsRef.current[recordsRef.current.length - 1];
    if (!last) return pickUpTail(sid);

    const signal = abortControllerRef.current?.signal;
    let renumbered = false;
    let taken = 0;
    inflightNewer.current = sid;
    try {
      const batch = await fetchWorkbenchRecords(sid, {
        after: last.seq,
        limit: PAGE_SIZE,
        signal,
      });
      if (activeSession.current !== sid || signal?.aborted) return 0;
      if (!batch.length || batch[0].id !== last.id) {
        renumbered = true;
      } else {
        // 按身份并，不按位置并：对照那一条自己会被认出来丢掉，剩下的才是真的新内容。
        setRecords((prev) => {
          const next = mergePushed(prev, batch);
          if (next === prev) return prev;
          recordsRef.current = next;
          setCachedRecords(sid, next, hasOlderRef.current);
          return next;
        });
        taken = batch.length - 1;
        if (taken > 0) hotUntil.current = Date.now() + HOT_WINDOW_MS;
      }
    } catch {
      // 增量取不到不打断看记录的人——下一次轮询再试。错误只在整流重取时才摆出来。
      return 0;
    } finally {
      if (inflightNewer.current === sid) inflightNewer.current = null;
    }
    // 重取放在闸门之外做：还占着 `inflightNewer` 的话，重取那一趟会被自己挡回去。
    return renumbered ? await pickUpTail(sid) : taken;
  }, [pickUpTail]);

  const reload = useCallback(async () => {
    if (!sessionId) return;
    // 重拉大多跟在发话后面——这一刻起会话是活的，轮询该醒了。
    hotUntil.current = Date.now() + HOT_WINDOW_MS;
    await loadTail(sessionId);
  }, [sessionId, loadTail]);

  // 排队投进去的那几个信封的编号。见 `markQueued` 与 `settleSent`。
  const queuedIds = useRef<Set<string>>(new Set());

  const markSent = useCallback((text: string, attachments = 0, skills: string[] = []) => {
    const now = Date.now();
    hotUntil.current = now + HOT_WINDOW_MS;
    fastUntil.current = now + FAST_POLL_WINDOW_MS;
    setAwaitingSince(now);
    setDeliveredAt(null);
    const id = `out-${now}-${outboundSeq.current++}`;
    setOutbound((prev) => [
      ...prev,
      {
        id,
        text: text.trim(),
        attachments,
        ...(skills.length ? { skills } : {}),
        at: now,
        state: 'sent',
      },
    ]);
    setTrails((prev) => [
      ...prev,
      {
        id,
        text: text.trim(),
        attachments,
        recordId: null,
        midTurn: false,
        steps: { on_its_way: now },
      },
    ]);
    setPace((n) => n + 1);
    return id;
  }, []);

  /**
   * 服务端说这一单是排队投进去的：信封当场换成「排队中」。
   *
   * 那一场正忙，这句话要等当前这一步结束才被读到——界面如实说排队，而不是一路显示
   * 「已发送」。换上这一档还有一处要紧：排队不设撤掉的上限（信封的「已发送」等太久会
   * 自己撤，排队本来就可能排很久），所以它一直挂到那句话真的落进流里为止。
   */
  const markQueued = useCallback((id?: string) => {
    if (!id) return;
    queuedIds.current.add(id);
    setOutbound((prev) =>
      prev.map((m) => (m.id === id && m.state !== 'queued' ? { ...m, state: 'queued' as const } : m))
    );
    setTrails((prev) =>
      prev.map((tr) =>
        tr.id === id && tr.steps.queued === undefined && !trailSettled(tr)
          ? { ...tr, midTurn: true, steps: { ...tr.steps, queued: Date.now() } }
          : tr
      )
    );
  }, []);

  const clearSent = useCallback((id?: string) => {
    fastUntil.current = 0;
    setOutbound((prev) => (id ? prev.filter((m) => m.id !== id) : []));
    const now = Date.now();
    setTrails((prev) =>
      prev.map((tr) =>
        (!id || tr.id === id) && !trailSettled(tr)
          ? { ...tr, steps: { ...tr.steps, failed: now } }
          : tr
      )
    );
    setAwaitingSince(null);
    setPace((n) => n + 1);
  }, []);

  const settleSent = useCallback((id?: string) => {
    if (!id) return;
    // 排队的那一单不收：接口是当场返回的，话还在队里。它由记录流去收——那句话落进流
    // 里的那一刻，信封才该退场。
    if (queuedIds.current.has(id)) return;
    setOutbound((prev) => prev.filter((m) => m.id !== id));
    // 接口等整轮说完才回：它一回来，这一句就答完了
    const now = Date.now();
    setTrails((prev) =>
      prev.map((tr) =>
        tr.id === id && !trailSettled(tr) ? { ...tr, steps: { ...tr.steps, answered: now } } : tr
      )
    );
  }, []);

  // 每来一批记录，把各份进度往前推。
  const trailCount = trails.length;
  useEffect(() => {
    setTrails((prev) => advanceTrails(prev, records));
  }, [records, trailCount]);

  /**
   * 刚投出去那些话，在流里走到哪一档了。
   *
   * 两种露面方式都算，因为**投进去的话本来就有两种落地形态**：agent 当时闲着，它成为
   * 一条用户发言；agent 正忙着，它成为一张插话卡（那种情况下会话记录里根本不会有用户
   * 发言，只认前一种会让插话永远等不到放行）。
   *
   * 后一种再分两步：卡上写着"还在队列里"就是**已入队列**，信封留着并换成排队那一档；
   * 写着已并入或已发出，说明它已经成了那一轮的一部分，信封退场。
   *
   * 比时刻是必须的：同一句话重发一遍时，不比时刻会让上一轮那条老记录当场"送达"。
   */
  useEffect(() => {
    if (!outbound.length) return;
    const next = outbound.map((msg) => {
      const landing = landingIn(records, msg);
      if (landing === 'say' || landing === 'drained') return null;
      if (landing === 'queued' && msg.state !== 'queued') {
        return { ...msg, state: 'queued' as const };
      }
      return msg;
    });
    // 一个都没变就别回写：这个效应看着 outbound，回写同一份内容会把自己叫醒一遍。
    if (next.every((m, i) => m === outbound[i])) return;
    setOutbound(next.filter((m): m is OutboundMessage => m !== null));
    // 走到这里说明至少有一条真的进了这场会话——输入区的发送按钮据此放回去。
    setDeliveredAt(Date.now());
  }, [records, outbound]);

  /**
   * 「已发送」等太久就把信封撤掉。
   *
   * 服务端那次投喂最多等 180 秒，到点还没在流里露过面，多半是它以一种对不上的形态落了
   * 盘（比如纯附件那一路正文由服务端代写）。挂着一个永不消失的信封，比不提示还糟。
   * 「已入队列」不设这道闸——排队本来就可能排很久，它的退场信号是那一轮说完。
   */
  useEffect(() => {
    const waiting = outbound.filter((m) => m.state === 'sent');
    if (!waiting.length) return;
    const due = Math.min(...waiting.map((m) => m.at + AWAIT_REPLY_CEILING_MS));
    const timer = setTimeout(
      () => {
        const now = Date.now();
        const stale = new Set(
          outbound
            .filter((m) => m.state === 'sent' && now >= m.at + AWAIT_REPLY_CEILING_MS)
            .map((m) => m.id)
        );
        setOutbound((prev) => prev.filter((m) => !stale.has(m.id)));
        // 认不出落地的那几句（纯附件那一路）停在 On its way 并撤掉，不假装送达
        setTrails((prev) =>
          prev.map((tr) =>
            stale.has(tr.id) && tr.steps.in_the_session === undefined && tr.steps.queued === undefined
              ? { ...tr, expired: true }
              : tr
          )
        );
      },
      Math.max(0, due - Date.now())
    );
    return () => clearTimeout(timer);
  }, [outbound]);

  // 等到 agent 真有动静就把"在等"撤掉。判据是**记录形态**，不是"记录变多了"——发完话
  // 重拉一次，多出来的第一条是用户自己刚说的那句，那不算 agent 开了口。
  useEffect(() => {
    if (awaitingSince === null) return;
    const spoke = records.some(
      (r) => r.ts >= awaitingSince - 1_000 && AGENT_ACTIVITY.has(r.kind)
    );
    // 跑在本机、跑完就完的那些命令（`/rename`、`/clear`）根本不会惊动模型，等 agent
    // 开口是在等一件永远不会发生的事——那句"在等"要一直挂到上限才自己撤掉，而命令其实
    // 早就跑完了。命令自己打印出来的那段就是回执，见到它就收。
    const printed = records.some(
      (r) =>
        r.ts >= awaitingSince - 1_000 &&
        r.kind === 'context.inject' &&
        r.payload.channel === 'local-command-output'
    );
    const stopped = records.some(
      (r) =>
        r.ts >= awaitingSince - 1_000 &&
        (isLifecycleStopRecord(r) || r.kind === 'interrupt')
    );
    if (spoke || printed || stopped) {
      setAwaitingSince(null);
      return;
    }
    // 等满上限就撤。挂着一句永不消失的"在等"，比不提示还糟。
    const remaining = awaitingSince + AWAIT_REPLY_CEILING_MS - Date.now();
    const timer = setTimeout(() => setAwaitingSince(null), Math.max(0, remaining));
    return () => clearTimeout(timer);
  }, [records, awaitingSince]);

  useEffect(() => {
    abortControllerRef.current?.abort();
    const controller = sessionId ? new AbortController() : null;
    abortControllerRef.current = controller;

    activeSession.current = sessionId;
    fastUntil.current = 0;
    // 上一场的动静不带过来：不清的话，刚跟 A 说过话再切去一场不开在 tmux 里的 B，B 会被
    // 当成活的接着轮询十五分钟。
    hotUntil.current = 0;
    queuedIds.current.clear();

    if (!sessionId) {
      recordsRef.current = [];
      hasOlderRef.current = false;
      setRecords([]);
      setRecordsSessionId(null);
      setHasOlder(false);
      setLoading(false);
      setLoadingOlder(false);
      setError(null);
      setAwaitingSince(null);
      setDeliveredAt(null);
      setOutbound([]);
      setTrails([]);
      return () => {
        controller?.abort();
        if (abortControllerRef.current === controller) {
          abortControllerRef.current = null;
        }
      };
    }

    const cached = getCachedRecords(sessionId);
    if (cached) {
      recordsRef.current = cached.records;
      hasOlderRef.current = cached.hasOlder;
      setRecords(cached.records);
      setRecordsSessionId(cached.records.length ? sessionId : null);
      setHasOlder(cached.hasOlder);
      setLoading(false);
      setLoadingOlder(false);
      setSettledFor(sessionId);
      setError(null);
      setAwaitingSince(null);
      setDeliveredAt(null);
      setOutbound([]);
      setTrails([]);
      if (cached.records.length > 0) {
        void appendNewer(sessionId);
      } else {
        void loadTail(sessionId, { silent: true, signal: controller?.signal });
      }
    } else {
      recordsRef.current = [];
      hasOlderRef.current = false;
      setRecords([]);
      setRecordsSessionId(null);
      setHasOlder(false);
      setLoadingOlder(false);
      setError(null);
      setAwaitingSince(null);
      setDeliveredAt(null);
      setOutbound([]);
      setTrails([]);
      void loadTail(sessionId, { signal: controller?.signal });
    }

    return () => {
      controller?.abort();
      if (abortControllerRef.current === controller) {
        abortControllerRef.current = null;
      }
      if (inflightNewer.current === sessionId) {
        inflightNewer.current = null;
      }
      if (inflightOlder.current === sessionId) {
        inflightOlder.current = null;
      }
    };
  }, [sessionId, loadTail, appendNewer]);

  /**
   * 会话开始在跑、手上却一条记录都没有：当场补取一次，不必等下一趟轮询。
   *
   * 新建的那一场正落在这条缝里——中栏在它的档案存在之前就切了过去，那一次取尾部取了个
   * 空。它在左栏露面并显示「在跑」的那一刻，档案已经落地了，正是补取的时机。轮询本身也
   * 兜得住，但那要再等满一档（五秒），而这一刻人正盯着一片空白等它出内容。
   */
  useEffect(() => {
    if (!sessionId || !live) return;
    if (recordsRef.current.length) return;
    void pickUpTail(sessionId);
  }, [sessionId, live, pickUpTail]);

  const loadOlder = useCallback(async () => {
    if (!sessionId || !hasOlder || loadingOlder || inflightOlder.current === sessionId) return;
    const signal = abortControllerRef.current?.signal;
    inflightOlder.current = sessionId;
    setLoadingOlder(true);
    try {
      const first = recordsRef.current[0];
      if (!first || activeSession.current !== sessionId) return;
      const start = Math.max(0, first.seq - PAGE_SIZE);
      const count = first.seq - start;
      if (count <= 0) {
        hasOlderRef.current = false;
        setHasOlder(false);
        setCachedRecords(sessionId, recordsRef.current, false);
        return;
      }
      const batch = await fetchWorkbenchRecords(sessionId, { after: start, limit: count, signal });
      if (activeSession.current !== sessionId || signal?.aborted) return;
      const nextHasOlder = start > 0;
      hasOlderRef.current = nextHasOlder;
      setRecords((prev) => {
        const ceiling = prev.length ? prev[0].seq : Number.POSITIVE_INFINITY;
        const older = batch.filter((r) => r.seq < ceiling);
        const next = older.length ? [...older, ...prev] : prev;
        recordsRef.current = next;
        setCachedRecords(sessionId, next, nextHasOlder);
        return next;
      });
      setHasOlder(nextHasOlder);
    } catch (e) {
      if (isAbortError(e) || signal?.aborted || activeSession.current !== sessionId) return;
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      if (inflightOlder.current === sessionId) inflightOlder.current = null;
      if (activeSession.current === sessionId) setLoadingOlder(false);
    }
  }, [sessionId, hasOlder, loadingOlder]);

  // 轮询：会话活着（`live`：开在 tmux 里，或 CoreAgent 那一场常驻进程还在；又或者刚刚
  // 还有过动静）且页面看得见时取增量。不活着、也没有动静的会话，点开那一刻取过一次就
  // 不再问（主人 09-30 定）。
  //
  // 首取是空的那一场再问一阵（见 `EMPTY_WAIT_MS`）。
  //
  // 节拍是两档的：平时五秒，刚发完话那一分半钟一秒。定时器因此不能是 setInterval——
  // 节拍要能在两趟之间改，所以每跑完一趟自己排下一趟。
  useEffect(() => {
    if (!sessionId) return;
    let cancelled = false;
    let timer: ReturnType<typeof setTimeout>;

    const schedule = () => {
      const interval =
        fastUntil.current > Date.now() ? FAST_POLL_INTERVAL_MS : POLL_INTERVAL_MS;
      timer = setTimeout(tick, interval);
    };

    const tick = async () => {
      if (cancelled) return;
      const visible = document.visibilityState === 'visible';
      const awake = liveRef.current || hotUntil.current >= Date.now();
      if (visible && awake) {
        await appendNewer(sessionId);
      }
      if (!cancelled) schedule();
    };

    schedule();
    return () => {
      cancelled = true;
      clearTimeout(timer);
    };
    // pace 变了就重排：换节拍必须连在飞的那个定时器一起换，否则"刚按下发送"还得先
    // 等满上一档的五秒——那五秒正是人盯着屏幕最想看到动静的五秒。
  }, [sessionId, appendNewer, pace]);

  // WebSocket：服务端有文件监听时直接推增量，比轮询快一整个量级。
  // 轮询留作兜底——WebSocket 断连时它还在跑。
  useEffect(() => {
    if (!sessionId) return;
    const sidRef = { current: sessionId };

    const onRecordsAppend = (msg: WebSocketMessage) => {
      const data = msg.data as Record<string, unknown> | undefined;
      if (!data || data.session_id !== sidRef.current) return;
      const batch = (data.records ?? []) as WorkbenchRecord[];
      if (!batch.length) return;
      setRecords((prev) => {
        // 顺序不托付给推送那一侧：见 mergePushed。推送只要错一次，人滚到底看见的就是
        // 一段很早的对话摆在最新内容前面，而界面上没有任何迹象说明发生了什么。
        const next = mergePushed(prev, batch);
        if (next === prev) return prev;
        recordsRef.current = next;
        setCachedRecords(sidRef.current, next, hasOlderRef.current);
        return next;
      });
      setRecordsSessionId(sidRef.current);
      hotUntil.current = Date.now() + HOT_WINDOW_MS;
    };

    const onTurnDone = (msg: WebSocketMessage) => {
      const data = msg.data as Record<string, unknown> | undefined;
      if (!data || data.session_id !== sidRef.current) return;
      hotUntil.current = Date.now() + HOT_WINDOW_MS;
      // 这一轮说完，队列就排到头了：还挂着"已入队列"的信封该退场。那句话此刻要么
      // 已经被并进刚说完的这一轮，要么正作为下一轮开跑，两种下场都在记录流里有位置。
      setOutbound((prev) => prev.filter((m) => m.state !== 'queued'));
      // 这一轮说完：已经进了会话的那几句都答完了。插话若是作为下一轮发出（submitted），
      // 那一轮的收尾还会再来一次，这里只收认得出落地的
      const now = Date.now();
      setTrails((prev) => {
        let changed = false;
        const next = prev.map((tr) => {
          if (trailSettled(tr)) return tr;
          if (tr.steps.in_the_session === undefined && tr.steps.folded_in === undefined) return tr;
          changed = true;
          return { ...tr, steps: { ...tr.steps, answered: now } };
        });
        return changed ? next : prev;
      });
    };

    const client = getWebSocketClient();
    const unsub1 = client.on(MessageType.SESSION_RECORDS_APPEND, onRecordsAppend);
    const unsub2 = client.on(MessageType.SESSION_TURN_DONE, onTurnDone);

    // 订阅 L1 统一账本对账下发的记录增量（当五道对账引擎补齐断连漏帧时立即并入记录流）
    const unsubLedger = useSessionLedgerStore.subscribe((state) => {
      const targetSid = sidRef.current;
      const entry = state.sessionsById[targetSid];
      if (!entry?.records.loaded || !entry.records.items.length) return;
      const localMaxSeq =
        recordsRef.current.length > 0
          ? recordsRef.current[recordsRef.current.length - 1].seq
          : -1;
      const ledgerMaxSeq = entry.records.items[entry.records.items.length - 1]?.seq ?? -1;
      if (ledgerMaxSeq <= localMaxSeq) return;
      setRecords((prev) => {
        const next = mergePushed(prev, entry.records.items);
        if (next === prev) return prev;
        recordsRef.current = next;
        recordsCache.set(targetSid, {
          records: next,
          hasOlder: hasOlderRef.current,
          updatedAt: Date.now(),
        });
        return next;
      });
      setRecordsSessionId(targetSid);
    });

    return () => {
      unsub1();
      unsub2();
      unsubLedger();
    };
  }, [sessionId]);

  return {
    records,
    recordsSessionId,
    loading: loading || (sessionId !== null && settledFor !== sessionId),
    loadingOlder,
    hasOlder,
    error,
    loadOlder,
    reload,
    awaitingAgent: awaitingSince !== null,
    outbound,
    deliveredAt,
    markSent,
    clearSent,
    markQueued,
    settleSent,
    trails,
  };
}
