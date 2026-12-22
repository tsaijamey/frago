/**
 * useAgentClients — 新建会话时能挑哪几家 CLI，以及新建这件事本身。
 *
 * **名单一律来自服务端。** 这里一个字都不写死："本机装了哪几家"是本机的事实，只有
 * 服务端问得到；而"frago 支持哪几家"出自 driver 注册表，前端再抄一份的话，接新家的人
 * 改完 driver 会发现界面上它根本不出现，而 driver 那侧一点异样都没有。
 *
 * **挑不了的那几家照样收下。** 服务端把它们连同理由一起给，界面摆出来但不可点——整个
 * 藏掉，人只会觉得"frago 不支持 codex"，而真相往往只是没装。
 *
 * **新建有两条路，因为编号的来路是两种。** claude 接受由调用方指定编号，点完创建当场
 * 就知道这一场叫什么；codex / opencode 的编号由它们自己分配，frago 要等会话起来后认领，
 * 所以中间有一段空窗。空窗期由 `waitForSession` 轮询把手，NEVER 假装编号已经有了——
 * 那会让界面跳进一场并不存在的会话，人看到一片空记录流，以为刚开的会话丢了。
 */

import { useEffect, useState } from 'react';
import i18n from '@/i18n';
import type {
  SessionLaunchFailureCode,
  SessionLaunchStage,
} from '@/ontology/runtime';

const API_BASE_URL = import.meta.env.VITE_API_URL || '';

export type CapabilityLevel = 'native' | 'adapted' | 'fallback' | 'unsupported';

export type AgentCapabilityMatrix = Record<string, CapabilityLevel>;

export interface AgentClient {
  agent_type: string;
  display_name: string;
  /** 本机装没装；null = 这一家没提供探测方式，判不出。 */
  installed: boolean | null;
  path: string | null;
  /** 工作台里的家族名；null = 记录读不回工作台。 */
  family: string | null;
  selectable: boolean;
  /** 摆在名字底下那一句：挑不了的理由，或"判不出装没装"的提醒。 */
  reason: string | null;
  /** 'caller' = 编号页面这边定；'claimed' = 起来之后认领，新建时要等一会儿。 */
  id_origin: 'caller' | 'claimed';
  /** 七大正交能力切面支持等级 */
  capabilities?: Record<string, string>;
  /** 运行形态："tmux_tui" | "tmux_kernel_host" | "headless_kernel" */
  execution_mode?: string;
  /** 是否运行在 tmux 窗格中 */
  runs_in_tmux?: boolean;
  /** 是否支持续接 */
  supports_resume?: boolean;
  /** 是否支持从会话划选起分支 */
  supports_branch?: boolean;
  /** 是否支持 For you 待输入态感知 */
  supports_for_you?: boolean;
  /** 综合能力等级评级："tier1" | "tier2" | "unsupported" */
  capability_tier?: string;
  /** Profile 配置激活模式 */
  profile_mode?: string;
}

/** 离线/初始默认能力矩阵兜底，与后端 AgentKernel 本体保持一致 */
export const DEFAULT_AGENT_CAPABILITIES: Record<string, Record<string, CapabilityLevel>> = {
  claude: {
    identity_probe: 'native',
    lifecycle_action: 'native',
    transcript_sync: 'native',
    awaiting_input_probe: 'adapted',
    busy_probe: 'native',
    context_watermark: 'native',
    hook_injection: 'native',
  },
  agy: {
    identity_probe: 'adapted',
    lifecycle_action: 'native',
    transcript_sync: 'adapted',
    awaiting_input_probe: 'fallback',
    busy_probe: 'adapted',
    context_watermark: 'adapted',
    hook_injection: 'adapted',
  },
  opencode: {
    identity_probe: 'adapted',
    lifecycle_action: 'native',
    transcript_sync: 'adapted',
    awaiting_input_probe: 'fallback',
    busy_probe: 'fallback',
    context_watermark: 'adapted',
    hook_injection: 'adapted',
  },
  codex: {
    identity_probe: 'adapted',
    lifecycle_action: 'native',
    transcript_sync: 'adapted',
    awaiting_input_probe: 'adapted',
    busy_probe: 'adapted',
    context_watermark: 'adapted',
    hook_injection: 'adapted',
  },
  coreagent: {
    identity_probe: 'native',
    lifecycle_action: 'native',
    transcript_sync: 'native',
    awaiting_input_probe: 'adapted',
    busy_probe: 'native',
    context_watermark: 'native',
    hook_injection: 'native',
  },
};

/** 查询某客户端指定切面的能力等级 */
export function getAgentCapability(
  agent: AgentClient | undefined,
  facet: string
): CapabilityLevel {
  if (!agent) return 'unsupported';
  if (agent.capabilities && agent.capabilities[facet]) {
    return agent.capabilities[facet] as CapabilityLevel;
  }
  const fallback = DEFAULT_AGENT_CAPABILITIES[agent.agent_type.toLowerCase()];
  return (fallback && fallback[facet]) || 'unsupported';
}

/** 是否支持从该客户端的会话起分支 */
export function supportsBranch(agent: AgentClient | undefined): boolean {
  if (!agent) return false;
  if (typeof agent.supports_branch === 'boolean') {
    return agent.supports_branch;
  }
  return Boolean(DEFAULT_AGENT_CAPABILITIES[agent.agent_type.toLowerCase()]);
}

/** 是否支持 For you 待输入态感知 */
export function supportsForYou(agent: AgentClient | undefined): boolean {
  if (!agent) return false;
  if (typeof agent.supports_for_you === 'boolean') {
    return agent.supports_for_you;
  }
  const cap = getAgentCapability(agent, 'awaiting_input_probe');
  return cap !== 'unsupported';
}

export interface PendingLaunch {
  handle: string;
  agent: string;
  display_name: string;
  cwd: string;
  /** 认到编号没有。null = 还在等。 */
  session_id: string | null;
  /** 后端权威准备期阶段枚举（launching / submitting / claiming / ready / failed）。 */
  stage?: SessionLaunchStage;
  /** 后端权威中文阶段文案（取自本体 stage_labels_zh）。 */
  stage_label?: string | null;
  /** 当前阶段起始时间戳（UTC epoch 毫秒整数）。 */
  stage_started_at?: number;
  /** 发起创建至今总耗时毫秒数（进入 ready/failed 后冻结）。 */
  elapsed_ms?: number;
  /** 当前阶段已持续耗时毫秒数（进入 ready/failed 后冻结）。 */
  stage_elapsed_ms?: number;
  /** 认领阶段独立预算秒数（认领型默认 40.0；caller 型为 0.0）。 */
  claim_budget_s?: number;
  /** 进入 claiming 后已消耗的认领计时毫秒数；尚未进入 claiming 或 caller 型时为 null。 */
  claim_elapsed_ms?: number | null;
  /** 活体闸门当前是否激活（true 表示已拦截强杀并进入保活认领）。 */
  liveness_guard_active?: boolean;
  /** 起会话这条路上出的错。有值就别再等了。 */
  error: string | null;
  /** 受控闭集失败原因码（11 码之一）；未失败时为 null。 */
  error_code?: SessionLaunchFailureCode | null;
  finished: boolean;
  /** 若由员工岗位发起，附带岗位编号、标题与主题色，供左栏启动卡即刻渲染色条。 */
  employee_id?: string | null;
  employee_title?: string | null;
  employee_color?: string | null;
}

/**
 * 一个默认槽位此刻的实况。与 `AgentClient` 分开：那个说的是「本机装了哪几家」，
 * 这个说的是「设置里默认用哪一家、它现在还能不能用」。
 */
export interface RoleKernelDefault {
  role: 'main' | 'worker';
  /** 这一档实际会落到哪一家。 */
  agent_kernel: string;
  /** 这一档是不是「跟随默认主 Agent」（只有 worker 会是 true）。 */
  follows_main: boolean;
  /** 判定依据：explicit / employee_pinned / worker_default / main_default / builtin_fallback。 */
  resolution_source: string;
  /** ready / not_installed / no_connection / unknown。 */
  availability: string;
  /** 命中历史失效默认。true 时界面回显该失效值并亮警示条，而不是把它藏起来。 */
  blocked: boolean;
  /** 失效原因代号（agent.defaultNotInstalled / agent.defaultNoConnection / agent.defaultDisabled）。 */
  block_reason: string | null;
  /** 若由已临时禁用的存量默认回退而来，记录原内核名（如 claude）。 */
  fallback_from?: string | null;
  /** 服务端附带的只读说明。 */
  note?: string | null;
}

export interface AgentClientsState {
  agents: AgentClient[];
  /** 服务端建议默认挑哪一家（保证能挑）；一家都挑不了时为 null。 */
  fallbackDefault: string | null;
  /** 设置里的「默认主 Agent」此刻的实况。 */
  mainDefault: RoleKernelDefault | null;
  /** 设置里的「默认 Worker」此刻的实况。 */
  workerDefault: RoleKernelDefault | null;
  /** 每一家活跃内核的可用性，供下拉把用不了的项置灰。 */
  availability: Record<string, string>;
  /** 后端代码层临时禁用的客户端清单（唯一权威真源，如 ["claude"]）。 */
  disabledHarnesses: string[];
  /** 首帧是否已就绪（命中内存/localStorage 缓存，或首次服务端请求已返回）。 */
  ready: boolean;
  loading: boolean;
  error: string | null;
}

export interface AgentsResponse {
  agents: AgentClient[];
  default: string | null;
  main_default?: RoleKernelDefault | null;
  worker_default?: RoleKernelDefault | null;
  availability?: Record<string, string>;
  disabled_harnesses?: string[];
}

export async function fetchAgents(options?: { refresh?: boolean }): Promise<AgentsResponse> {
  const query = options?.refresh ? '?refresh=1' : '';
  const res = await fetch(`${API_BASE_URL}/api/workbench/agents${query}`);
  if (!res.ok) {
    throw new Error(i18n.t('workbench.errors.agentsFetchFailed', { status: res.status }));
  }
  return (await res.json()) as AgentsResponse;
}

async function readError(res: Response, fallback: string): Promise<string> {
  try {
    const body = (await res.json()) as { detail?: string };
    return body.detail || fallback;
  } catch {
    return fallback;
  }
}

/**
 * 起一场新会话，第一句话可以带附件。
 *
 * 附件与「对着一场已有的会话说话」走的是同一条路：内容以 base64 交上去，服务端落盘，
 * 把它那一侧的绝对路径拼进第一句话。第一句最需要这个——人往往一上来就要说"照着这张图
 * 改"，从前这里只收文字，那张图只能等会话起来之后再补发一次。
 *
 * `employee` 是点哪张员工卡片起的这一场。给了编号，服务端把该员工的业务语境块拼在第一句话
 * 最前面（`<frago-employee …>` 那一块：岗位、工作范畴、纳管的目录索引、知识域与配方名）。
 * 编号对不上任何员工时服务端回 400 而不是当成没写——人以为这一场带着员工画像起来的，
 * 实际什么都没带，等 agent 答偏了才发现，那时已经查不回原因。
 *
 * 员工自己配了起始目录、而这一场又没另指定时，`cwd` 可以留空，由服务端取员工那一栏。
 */
export async function createSession(input: {
  agent: string;
  cwd: string;
  text: string;
  images?: string[];
  documents?: { name: string; data: string }[];
  skills?: string[];
  employee?: string;
}): Promise<PendingLaunch> {
  const res = await fetch(`${API_BASE_URL}/api/workbench/sessions`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(input),
  });
  if (!res.ok) {
    throw new Error(
      await readError(res, i18n.t('workbench.errors.createFailed', { status: res.status }))
    );
  }
  return (await res.json()) as PendingLaunch;
}

/** 一次交接的回执：新会话照常是一次新建，外加第一句话与两场各起的名字。 */
export interface HandoffLaunch extends PendingLaunch {
  /** 服务端拼好、已经投给新会话的第一句话。 */
  text: string;
  /** 原会话改成的名字。 */
  old_title: string;
  /** 新会话的名字。 */
  new_title: string;
}

/**
 * 把这场会话交接给一场新会话：同一家、同一目录，第一句话由服务端拼好。
 *
 * 拼什么、怎么起名都在服务端（`POST /api/workbench/sessions/{sid}/handoff`），这一侧只拿
 * 回执接上启动流程，NEVER 在页面上另拼一份。
 */
export async function handoffSession(sessionId: string): Promise<HandoffLaunch> {
  const res = await fetch(
    `${API_BASE_URL}/api/workbench/sessions/${encodeURIComponent(sessionId)}/handoff`,
    { method: 'POST' }
  );
  if (!res.ok) {
    throw new Error(
      await readError(res, i18n.t('workbench.errors.createFailed', { status: res.status }))
    );
  }
  return (await res.json()) as HandoffLaunch;
}

export async function fetchPending(handle: string): Promise<PendingLaunch> {
  const res = await fetch(
    `${API_BASE_URL}/api/workbench/sessions/pending/${encodeURIComponent(handle)}`
  );
  if (!res.ok) {
    throw new Error(
      await readError(res, i18n.t('workbench.errors.pendingFetchFailed', { status: res.status }))
    );
  }
  return (await res.json()) as PendingLaunch;
}

/**
 * 等这次新建报出会话编号。
 *
 * 起手快、越等越慢：codex 的记录文件在 TUI 起来那一刻就建好（几秒），opencode 要等首轮
 * 提交落库（久一些）。一律按最慢的节奏问，前者要白等好几拍。
 *
 * **等不到不返回一个编造的编号。** 服务端说这次起失败了（`error`），或者首轮都跑完了还
 * 没认到（`finished` 且没编号），就抛出来让调用方去报——让界面跳进一场并不存在的会话，
 * 比直说"没起来"坏得多。
 */
export async function waitForSession(
  handle: string,
  options: { signal?: AbortSignal } = {}
): Promise<string> {
  const delays = [
    700, 700, 1000, 1000, 1500, 1500, 2000, 2000, 3000, 3000,
    5000, 5000, 5000, 5000, 5000, 5000, 5000, 5000, 5000, 5000,
    5000, 5000, 5000, 5000,
  ];
  for (const delay of delays) {
    await new Promise((r) => setTimeout(r, delay));
    if (options.signal?.aborted) throw new Error(i18n.t('workbench.errors.cancelled'));
    const launch = await fetchPending(handle);
    if (launch.session_id) return launch.session_id;
    if (launch.error) throw new Error(launch.error);
    if (launch.finished) {
      throw new Error(i18n.t('workbench.errors.noSessionId', { name: launch.display_name }));
    }
  }
  throw new Error(i18n.t('workbench.errors.waitTimeout'));
}

const AGENT_CLIENTS_STORAGE_KEY = 'frago-workbench-agent-clients-v1';
const AGENT_CLIENTS_STORAGE_TTL_MS = 24 * 60 * 60 * 1000;
const AGENT_CLIENTS_FRESH_MS = 15_000;

interface PersistedAgentClientsSnapshot {
  savedAt: number;
  payload: AgentsResponse;
}

let _cachedAgentClients: AgentsResponse | null = null;
let _cachedAt = 0;
let _hasLoadedAgentClients = false;
let _inflightFetch: Promise<AgentsResponse> | null = null;
const _agentClientsListeners = new Set<() => void>();

function notifyAgentClientsListeners(): void {
  for (const listener of _agentClientsListeners) {
    try {
      listener();
    } catch {
      /* ignore subscriber errors */
    }
  }
}

function readPersistedAgentClients(): AgentsResponse | null {
  if (typeof window === 'undefined' || typeof window.localStorage === 'undefined') return null;
  try {
    const raw = window.localStorage.getItem(AGENT_CLIENTS_STORAGE_KEY);
    if (!raw) return null;
    const parsed = JSON.parse(raw) as Partial<PersistedAgentClientsSnapshot>;
    if (
      !parsed ||
      typeof parsed.savedAt !== 'number' ||
      !parsed.payload ||
      !Array.isArray(parsed.payload.agents) ||
      parsed.payload.agents.length === 0
    ) {
      return null;
    }
    if (Date.now() - parsed.savedAt > AGENT_CLIENTS_STORAGE_TTL_MS) {
      return null;
    }
    return parsed.payload;
  } catch {
    return null;
  }
}

function writePersistedAgentClients(payload: AgentsResponse): void {
  if (typeof window === 'undefined' || typeof window.localStorage === 'undefined') return;
  if (!Array.isArray(payload.agents) || payload.agents.length === 0) return;
  try {
    const snapshot: PersistedAgentClientsSnapshot = {
      savedAt: Date.now(),
      payload,
    };
    window.localStorage.setItem(AGENT_CLIENTS_STORAGE_KEY, JSON.stringify(snapshot));
  } catch {
    /* 隐私模式或容量满时静默降级为纯内存态 */
  }
}

function getWarmAgentClients(): AgentsResponse | null {
  if (_cachedAgentClients && _cachedAgentClients.agents.length > 0) {
    return _cachedAgentClients;
  }
  const persisted = readPersistedAgentClients();
  if (persisted) {
    _cachedAgentClients = persisted;
    return persisted;
  }
  return null;
}

/** 合并并发在途请求并写通内存与 localStorage 快照，供预热与多视图复用。 */
function loadAgentClients(options?: { refresh?: boolean }): Promise<AgentsResponse> {
  const forceRefresh = Boolean(options?.refresh);
  if (!forceRefresh && _inflightFetch) {
    return _inflightFetch;
  }
  const promise = fetchAgents(forceRefresh ? { refresh: true } : undefined)
    .then((body) => {
      _cachedAgentClients = body;
      _cachedAt = Date.now();
      _hasLoadedAgentClients = true;
      writePersistedAgentClients(body);
      notifyAgentClientsListeners();
      return body;
    })
    .finally(() => {
      if (_inflightFetch === promise) {
        _inflightFetch = null;
      }
    });
  _inflightFetch = promise;
  return promise;
}

/** 启动期空闲预热本机客户端清单（合并在途请求，失败静默不打扰首屏）。 */
export async function warmupAgentClients(options?: {
  refresh?: boolean;
}): Promise<AgentsResponse | null> {
  const forceRefresh = Boolean(options?.refresh);
  if (
    !forceRefresh &&
    _cachedAgentClients &&
    _cachedAgentClients.agents.length > 0 &&
    _cachedAt > 0 &&
    Date.now() - _cachedAt < AGENT_CLIENTS_FRESH_MS
  ) {
    return _cachedAgentClients;
  }
  try {
    return await loadAgentClients(forceRefresh ? { refresh: true } : undefined);
  } catch {
    return getWarmAgentClients();
  }
}

/**
 * 当前是否已拿到至少一份客户端清单快照（命中内存/localStorage 缓存，或首次服务端请求已返回）。
 * 全新浏览器冷启动首帧在首次请求返回前为 false，用于门控下游 Hook 避免竞态请求。
 */
export function isAgentClientsReady(): boolean {
  return _hasLoadedAgentClients || getWarmAgentClients() !== null;
}

/** 只读读取最近一次从服务端缓存到的代码层禁用底座清单，供跨组件无侵入协同。 */
export function getCachedDisabledHarnesses(): string[] {
  const snap = _cachedAgentClients ?? getWarmAgentClients();
  return Array.isArray(snap?.disabled_harnesses) ? snap.disabled_harnesses : [];
}

/** 订阅客户端清单缓存更新（用于跨 Hook 同步 disabled_harnesses 与就绪态）。 */
export function subscribeAgentClientsCache(listener: () => void): () => void {
  _agentClientsListeners.add(listener);
  return () => {
    _agentClientsListeners.delete(listener);
  };
}

/** 轻量只读 Hook：订阅全局客户端清单缓存是否已完成首帧就绪（不额外触发 HTTP 请求）。 */
export function useAgentClientsReady(): boolean {
  const [ready, setReady] = useState<boolean>(() => isAgentClientsReady());
  useEffect(() => {
    const sync = () => setReady(isAgentClientsReady());
    sync();
    return subscribeAgentClientsCache(sync);
  }, []);
  return ready;
}

/** 轻量只读 Hook：订阅全局客户端清单缓存中的 disabled_harnesses（不额外触发 HTTP 请求）。 */
export function useDisabledHarnesses(): string[] {
  const [disabled, setDisabled] = useState<string[]>(() => getCachedDisabledHarnesses());
  useEffect(() => {
    const sync = () => setDisabled(getCachedDisabledHarnesses());
    sync();
    return subscribeAgentClientsCache(sync);
  }, []);
  return disabled;
}

/** 重置客户端内存与持久化快照缓存（设置页变更默认内核/连接后及单测隔离使用）。 */
export function resetAgentClientsCache(): void {
  _cachedAgentClients = null;
  _cachedAt = 0;
  _hasLoadedAgentClients = false;
  _inflightFetch = null;
  if (typeof window !== 'undefined' && typeof window.localStorage !== 'undefined') {
    try {
      window.localStorage.removeItem(AGENT_CLIENTS_STORAGE_KEY);
    } catch {
      /* ignore */
    }
  }
  notifyAgentClientsListeners();
}

/**
 * 统一本机客户端清单 Hook：
 * - 首帧直接从内存或 `localStorage` 轻量快照水合（0ms 亮出可用内核，刷新后首次打开弹窗也不闪「正在看本机装了哪几家…」）；
 * - 并发调用自动合并为单条在途 HTTP 请求；
 * - 15 秒内已向服务端核验过的热缓存直接免请求复用，超过窗口则在后台静默校准。
 */
export function useAgentClients(enabled: boolean): AgentClientsState {
  const initialWarm = getWarmAgentClients();
  const [agents, setAgents] = useState<AgentClient[]>(() => initialWarm?.agents ?? []);
  const [fallbackDefault, setFallbackDefault] = useState<string | null>(
    () => initialWarm?.default ?? null
  );
  const [mainDefault, setMainDefault] = useState<RoleKernelDefault | null>(
    () => initialWarm?.main_default ?? null
  );
  const [workerDefault, setWorkerDefault] = useState<RoleKernelDefault | null>(
    () => initialWarm?.worker_default ?? null
  );
  const [availability, setAvailability] = useState<Record<string, string>>(
    () => initialWarm?.availability ?? {}
  );
  const [disabledHarnesses, setDisabledHarnesses] = useState<string[]>(
    () => initialWarm?.disabled_harnesses ?? _cachedAgentClients?.disabled_harnesses ?? []
  );
  const [ready, setReady] = useState<boolean>(() => isAgentClientsReady());
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    const syncFromCache = () => {
      const snap = _cachedAgentClients;
      if (!snap) {
        setReady(isAgentClientsReady());
        return;
      }
      setAgents(snap.agents ?? []);
      setFallbackDefault(snap.default ?? null);
      setMainDefault(snap.main_default ?? null);
      setWorkerDefault(snap.worker_default ?? null);
      setAvailability(snap.availability ?? {});
      setDisabledHarnesses(snap.disabled_harnesses ?? []);
      setReady(true);
      setLoading(false);
      setError(null);
    };
    _agentClientsListeners.add(syncFromCache);
    return () => {
      _agentClientsListeners.delete(syncFromCache);
    };
  }, []);

  useEffect(() => {
    if (!enabled) return;
    let alive = true;
    const warm = getWarmAgentClients();
    const hasWarmCache = warm !== null && warm.agents.length > 0;
    if (hasWarmCache && warm) {
      setAgents(warm.agents);
      setFallbackDefault(warm.default ?? null);
      setMainDefault(warm.main_default ?? null);
      setWorkerDefault(warm.worker_default ?? null);
      setAvailability(warm.availability ?? {});
      setDisabledHarnesses(warm.disabled_harnesses ?? []);
      setReady(true);
      setLoading(false);
    } else if (_hasLoadedAgentClients && _cachedAgentClients) {
      setAgents(_cachedAgentClients.agents ?? []);
      setFallbackDefault(_cachedAgentClients.default ?? null);
      setMainDefault(_cachedAgentClients.main_default ?? null);
      setWorkerDefault(_cachedAgentClients.worker_default ?? null);
      setAvailability(_cachedAgentClients.availability ?? {});
      setDisabledHarnesses(_cachedAgentClients.disabled_harnesses ?? []);
      setReady(true);
      setLoading(false);
    } else {
      setLoading(true);
    }
    setError(null);

    const isTestEnv = import.meta.env.MODE === 'test';
    const isFreshInTab =
      !isTestEnv && hasWarmCache && _cachedAt > 0 && Date.now() - _cachedAt < AGENT_CLIENTS_FRESH_MS;
    if (isFreshInTab) {
      return () => {
        alive = false;
      };
    }

    loadAgentClients()
      .then((body) => {
        if (!alive) return;
        const nextAgents = body.agents ?? [];
        setAgents(nextAgents);
        setFallbackDefault(body.default ?? null);
        setMainDefault(body.main_default ?? null);
        setWorkerDefault(body.worker_default ?? null);
        setAvailability(body.availability ?? {});
        setDisabledHarnesses(body.disabled_harnesses ?? []);
        setReady(true);
      })
      .catch((e: unknown) => {
        if (!alive) return;
        if (hasWarmCache) return;
        // 取不到就明说取不到。悄悄退回单一底座会让人以为本机只装了这一家。
        setError(e instanceof Error ? e.message : i18n.t('workbench.errors.agentsFetchFailedPlain'));
        setAgents([]);
      })
      .finally(() => {
        if (alive) setLoading(false);
      });
    return () => {
      alive = false;
    };
  }, [enabled]);

  return {
    agents,
    fallbackDefault,
    mainDefault,
    workerDefault,
    availability,
    disabledHarnesses,
    ready,
    loading,
    error,
  };
}

/**
 * 这次该默认选中哪一家 —— 「新建会话」这类**要选一个能跑的**入口用。
 *
 * **默认只来自服务端。** 从前这里会先读 `localStorage['frago-workbench-last-agent']`，
 * 于是人只要临时切一次 Agent，浏览器就死死记住那一次，之后每一场新会话都忘了切回
 * 自己的主力——临时切换本该只管那一次。现在那条记忆彻底不参与默认决策。
 *
 * 优先序：设置里的「默认主 Agent」（它**现在挑得了**时）→ 服务端建议的那个 →
 * 清单里第一个能挑的。
 *
 * **配的那一家本机挑不了时不选中它。** 那种情况下界面该做的不是替人挑一家顶上，
 * 而是亮出警示条说清「你配的那家没了，去设置改，或本次改选别的」——人当场看得见
 * 自己选的是谁，也看得见默认那家为什么不在。这一条与设置页/桌面顶栏不同：那两处
 * 是**回显现状**的地方，要把失效值摆出来；这里是**要选一个能跑的**的地方。
 */
export function pickDefaultAgent(
  agents: AgentClient[],
  fallbackDefault: string | null,
  mainDefault?: RoleKernelDefault | null
): string | null {
  const selectable = agents.filter((a) => a.selectable);
  const configured = mainDefault?.agent_kernel ?? null;
  if (configured && selectable.some((a) => a.agent_type === configured)) return configured;
  if (!selectable.length) return null;
  if (fallbackDefault && selectable.some((a) => a.agent_type === fallbackDefault)) {
    return fallbackDefault;
  }
  return selectable[0].agent_type;
}

/**
 * 把服务端给的那个「为什么挑不了」的代号说成当前语言。
 *
 * 服务端只判断是哪一种情况，不发成品文案——它不知道此刻的人在读中文还是英文。从前它
 * 发的是现成的中文句子，于是英文界面上那一行冒出一句中文，而且两侧都修不了：前端拿到
 * 的是一句话，看不出它在说什么；后端不知道该说哪种语言。
 *
 * 查不到词条时原样返回那个代号。难看，但看得出是哪一种情况——显示空白则什么都看不出，
 * 而这一行存在的全部意义就是告诉人为什么这一家点不了。
 */
export function agentReasonText(code: string | null | undefined): string | null {
  if (!code) return null;
  const key = `agent.${code.replace(/^agent\./, '')}`;
  const said = i18n.t(key);
  return said === key ? code : said;
}

/** 一个岗位的绑定方式，与后端 `EmployeePostRecord.kernel_mode` 同名同义。 */
export interface EmployeeKernelBinding {
  agent_kernel?: string | null;
  kernel_mode?: string | null;
}

/**
 * 选中某个员工时，这一档该用哪一家内核 —— 各入口共用的一句话。
 *
 * 次序是 P2 岗位专配固定 > P3 全局默认主 Agent，与后端本体那一份投影一致。
 * **历史员工没有 `kernel_mode` 字段**（服务端读出来是 `follow_main`），所以它跟随
 * 默认主 Agent，不被当年随手填的 `agent_kernel` 顶掉——那正是这次要消灭的那件事：
 * 用户在设置里好不容易设好主力 Agent，一打开弹窗又被某位员工的历史字段带跑。
 */
export function resolveEmployeeKernel(
  employee: EmployeeKernelBinding | null | undefined,
  mainDefault: RoleKernelDefault | null | undefined,
  fallbackDefault: string | null
): string | null {
  if (employee?.kernel_mode === 'pinned' && employee.agent_kernel) {
    return employee.agent_kernel;
  }
  return mainDefault?.agent_kernel ?? fallbackDefault;
}

/**
 * 这一档是不是「跟随默认主 Agent」——界面据此决定标「跟随默认 · X」还是「岗位专配 · X」。
 * 与 :func:`resolveEmployeeKernel` 用同一条判据，两处各判一次迟早说不到一块去。
 */
export function employeeFollowsMain(employee: EmployeeKernelBinding | null | undefined): boolean {
  return employee?.kernel_mode !== 'pinned' || !employee?.agent_kernel;
}
