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
  /** 起会话这条路上出的错。有值就别再等了。 */
  error: string | null;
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
  /** 失效原因代号（agent.defaultNotInstalled / agent.defaultNoConnection）。 */
  block_reason: string | null;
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
  loading: boolean;
  error: string | null;
}

export interface AgentsResponse {
  agents: AgentClient[];
  default: string | null;
  main_default?: RoleKernelDefault | null;
  worker_default?: RoleKernelDefault | null;
  availability?: Record<string, string>;
}

export async function fetchAgents(): Promise<AgentsResponse> {
  const res = await fetch(`${API_BASE_URL}/api/workbench/agents`);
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

let _cachedAgentClients: AgentsResponse | null = null;

/** 重置模块级客户端缓存（设置页变更默认内核后及单测隔离使用）。 */
export function resetAgentClientsCache(): void {
  _cachedAgentClients = null;
}

let _cachedAgentClients: { agents: AgentClient[]; fallbackDefault: string | null } | null = null;

/** 重置模块级客户端缓存（仅供单测隔离使用）。 */
export function resetAgentClientsCache(): void {
  _cachedAgentClients = null;
}

/**
 * 清单只在对话框打开时取一次，并复用进程内内存缓存 + 后台 SWR 静默刷新。
 *
 * 装没装是台面下的事实，不会在对话框开着的这十几秒里变；定时重取只会让一个静止的
 * 列表反复闪。`enabled` 关掉时不发请求——对话框没开就去问一遍，纯属白花。
 */
export function useAgentClients(enabled: boolean): AgentClientsState {
  const [agents, setAgents] = useState<AgentClient[]>(() => _cachedAgentClients?.agents ?? []);
  const [fallbackDefault, setFallbackDefault] = useState<string | null>(
    () => _cachedAgentClients?.default ?? null
  );
  const [mainDefault, setMainDefault] = useState<RoleKernelDefault | null>(
    () => _cachedAgentClients?.main_default ?? null
  );
  const [workerDefault, setWorkerDefault] = useState<RoleKernelDefault | null>(
    () => _cachedAgentClients?.worker_default ?? null
  );
  const [availability, setAvailability] = useState<Record<string, string>>(
    () => _cachedAgentClients?.availability ?? {}
  );
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (!enabled) return;
    let alive = true;
    const hasWarmCache = _cachedAgentClients !== null && _cachedAgentClients.agents.length > 0;
    if (hasWarmCache && _cachedAgentClients) {
      setAgents(_cachedAgentClients.agents);
      setFallbackDefault(_cachedAgentClients.default ?? null);
      setMainDefault(_cachedAgentClients.main_default ?? null);
      setWorkerDefault(_cachedAgentClients.worker_default ?? null);
      setAvailability(_cachedAgentClients.availability ?? {});
      setLoading(false);
    } else {
      setLoading(true);
    }
    setError(null);
    fetchAgents()
      .then((body) => {
        if (!alive) return;
        const nextAgents = body.agents ?? [];
        _cachedAgentClients = body;
        setAgents(nextAgents);
        setFallbackDefault(body.default ?? null);
        setMainDefault(body.main_default ?? null);
        setWorkerDefault(body.worker_default ?? null);
        setAvailability(body.availability ?? {});
      })
      .catch((e: unknown) => {
        if (!alive) return;
        if (hasWarmCache) return;
        // 取不到就明说取不到。悄悄退回"只有 claude"会让人以为本机只装了这一家。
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

  return { agents, fallbackDefault, mainDefault, workerDefault, availability, loading, error };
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
