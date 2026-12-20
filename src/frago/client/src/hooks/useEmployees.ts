/**
 * useEmployees — 员工页在界面这一侧的取数。
 *
 * 一个员工就是一个岗位编制（`~/.frago/employees/<编号>.json`）：它管着哪几块 `~/.frago/data`
 * 目录、管着哪些知识域与配方、起会话时默认用哪家内核。服务端 `routes/employees.py` 把读写
 * 与领地校验全做完了，这一侧只负责取、存、把服务端的原话摆出来。
 *
 * **清单为空是服务端的事，不是这一页的事。** 服务端读清单时发现一个员工都没有，会先落一个
 * 内置的 `stock` 岗位再回。这一侧 NEVER 自己造一个占位岗位——那会让「本机有哪些岗位」这句话
 * 有两个来源，而其中一个凭空编。
 *
 * 两类失败分开报：清单取不到（服务没起来、路由没挂）与某个员工的详情取不到（编号不存在）。
 * 前者整页说取不到，后者只让那一张卡片说。
 */

import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import i18n from '@/i18n';
import { useDataStore } from '@/stores/dataStore';
import type {
  EmployeeAvatarResolved,
  EmployeeAvatarSpec,
} from '@/utils/employeeAvatar';
import type { EmployeeItem } from '@/types/api';
import type {
  EmployeeActivityState,
  EmployeeActiveTaskProjection,
  EmployeeWorkSource,
  EmployeeWorkSourceCounts,
  EmployeeWorkSummaryProjection,
  EmployeesGlobalSummaryProjection,
} from '@/ontology/runtime';

export type {
  EmployeeAvatarResolved,
  EmployeeAvatarSpec,
  EmployeeActivityState,
  EmployeeWorkSource,
  EmployeeWorkSourceCounts,
};
export type EmployeeActiveTask = EmployeeActiveTaskProjection;
export type EmployeeWorkSummary = EmployeeWorkSummaryProjection;
export type EmployeesGlobalSummary = EmployeesGlobalSummaryProjection;

const API_BASE_URL = import.meta.env.VITE_API_URL || '';

/** 一个员工编制的本体，字段与服务端的 `EmployeePostRecord` 对齐。 */
export interface EmployeePost {
  member_post_id: string;
  title: string;
  agent_kernel: string;
  /**
   * 岗位绑定方式：`follow_main`（随设置页的「默认主 Agent」联动）或 `pinned`
   * （长期固定用 `agent_kernel`）。历史员工文件没有这个字段，服务端读出来是
   * `follow_main`——界面照它显示成跟随档。
   */
  kernel_mode?: 'follow_main' | 'pinned';
  description: string;
  work_scope: string;
  cwd: string;
  knowledge_domains: string[];
  recipes: string[];
  data_slots: string[];
  schedule_ids: string[];
  active_session_ids: string[];
  allowed_commands: string[];
  skills?: string[];
  color?: string;
  avatar?: EmployeeAvatarSpec;
  avatar_resolved?: EmployeeAvatarResolved;
  created_at: string;
  updated_at: string;
  last_used_at?: string | null;
  /** 该员工名下会话统计（active: 运行中/待拍板；total: 历史与在办总会话数）。 */
  session_counts?: {
    active: number;
    total: number;
  };
  /** 后端权威本体单口径实时工作投影（含活动状态、各来源计数与最多在办任务明细）。轻视图 `?view=picker` 省略此字段。 */
  work_summary?: EmployeeWorkSummary;
  /** 清单接口顺带给的一行总览：几个槽位、每个槽位几项、合计几项。轻视图 `?view=picker` 省略此字段。 */
  data_summary?: {
    slot_count: number;
    entry_count: number;
    slots: { slot_path: string; exists: boolean; entry_count: number }[];
  };
}

/** 一个槽位扫出来的那一层：槽位本身就是一件件工作的容器，再往下是每件工作的内部。 */
export interface DataSlotScan {
  slot_path: string;
  resolved_path: string;
  exists: boolean;
  total_count: number;
  entries: { name: string; summary: string; file_count: number }[];
}

/** 账本里一条认领项的来路：叫什么、凭什么认的。 */
export interface ClaimedSlot {
  path: string;
  name: string;
  /** 是不是人手绑的（而不是巡检认出来的）。 */
  bound?: boolean;
  /** 巡检时靠什么认出来的，如 `name` / `entry_summary`。 */
  discovered_by?: string;
  /** 认领依据的原文片段，让人能核对「凭什么说这块归他」。 */
  evidence?: string;
}

export interface ClaimedRecipe {
  name: string;
  display_title?: string;
  description?: string;
}

export interface ClaimedDomain {
  name: string;
  purpose?: string;
  doc_count?: number;
}

export interface ClaimedSession {
  session_id: string;
  title: string;
  first_prompt_summary?: string;
}

export interface ClaimedGlossaryTerm {
  term: string;
  meaning: string;
  mapped_targets?: string[];
}

/**
 * 账本摘要 —— 员工自己巡检一趟认下了什么。
 *
 * 四栏各有一个「几条」的计数，明细在 `claimed_details` 里。计数与明细分开，是因为列表接口
 * 只要计数（卡片上那一行摘要），而弹窗要明细。`claimed_details` 可以没有：老账本没存明细
 * 时不代表「一条没认」，所以页面 NEVER 拿它缺席当空。
 */
export interface LedgerSummary {
  member_post_id: string;
  updated_at: string;
  last_synced_at: string;
  claimed_resources: {
    data_slots: string[];
    recipe_count: number;
    knowledge_domain_count: number;
    matched_session_count: number;
  };
  claimed_details?: {
    data_slots: ClaimedSlot[];
    recipes: ClaimedRecipe[];
    knowledge_domains: ClaimedDomain[];
    matched_sessions: ClaimedSession[];
    glossary: ClaimedGlossaryTerm[];
  };
  excluded_resources?: {
    data_slots: string[];
    recipes: string[];
    knowledge_domains: string[];
  };
}

/** 本机上还能往这个员工身上绑的东西：数据目录、知识域、配方各一份候选。 */
export interface AvailableResources {
  data_slots: { path: string; name: string }[];
  knowledge_domains: { name: string; purpose: string }[];
  recipes: { name: string; display_title: string; description: string }[];
}

/** 某个员工的详情：编制本身、领地索引、账本、可补绑的候选，以及新会话会自动带入的那段语境原文。 */
export interface EmployeeDetail {
  employee: EmployeePost;
  managed_data: {
    member_post_id: string;
    data_slots: DataSlotScan[];
    knowledge_domains: string[];
    recipes: string[];
  };
  /** 还没巡检过的岗位没有账本，这里是 null——那是「还没查」，不是「没查到」。 */
  ledger?: LedgerSummary | null;
  available_resources?: AvailableResources;
  business_context_block: string;
}

/** 建或改一个员工时交上去的那一份。`cwd` / `work_scope` 给 null 表示这一栏不动。 */
export interface EmployeeUpsert {
  member_post_id: string;
  title: string;
  agent_kernel: string;
  /** 岗位绑定方式。给 null 表示这一栏不动，沿用磁盘上已有的值。 */
  kernel_mode?: 'follow_main' | 'pinned' | null;
  description: string;
  work_scope: string | null;
  cwd: string | null;
  knowledge_domains: string[];
  recipes: string[];
  data_slots: string[];
  schedule_ids: string[];
  allowed_commands: string[];
  skills?: string[];
  color?: string;
}

async function readError(res: Response, fallback: string): Promise<string> {
  try {
    const body = (await res.json()) as { detail?: string };
    return body.detail || fallback;
  } catch {
    return fallback;
  }
}

export interface FetchEmployeesOptions {
  view?: 'full' | 'picker';
  signal?: AbortSignal;
}

export interface FetchEmployeesResult {
  employees: EmployeePost[];
  total: number;
  summary: EmployeesGlobalSummary | null;
}

export async function fetchEmployeesWithSummary(
  options?: FetchEmployeesOptions
): Promise<FetchEmployeesResult> {
  const qs = options?.view === 'picker' ? '?view=picker' : '';
  const url = `${API_BASE_URL}/api/employees${qs}`;
  const res = options?.signal ? await fetch(url, { signal: options.signal }) : await fetch(url);
  if (!res.ok) {
    throw new Error(
      await readError(res, i18n.t('employees.errors.listFailed', { status: res.status }))
    );
  }
  const body = (await res.json()) as {
    employees?: EmployeePost[];
    total?: number;
    summary?: EmployeesGlobalSummary | null;
  };
  const employees = body.employees ?? [];
  return {
    employees,
    total: typeof body.total === 'number' ? body.total : employees.length,
    summary: body.summary ?? null,
  };
}

export async function fetchEmployees(options?: FetchEmployeesOptions): Promise<EmployeePost[]> {
  const result = await fetchEmployeesWithSummary(options);
  return result.employees;
}

export interface FetchEmployeeOptions {
  includeAvailable?: boolean;
  signal?: AbortSignal;
}

export async function fetchEmployee(
  memberPostId: string,
  options?: FetchEmployeeOptions
): Promise<EmployeeDetail> {
  const qs = options?.includeAvailable === false ? '?include_available=false' : '';
  const url = `${API_BASE_URL}/api/employees/${encodeURIComponent(memberPostId)}${qs}`;
  const res = options?.signal ? await fetch(url, { signal: options.signal }) : await fetch(url);
  if (!res.ok) {
    throw new Error(
      await readError(res, i18n.t('employees.errors.detailFailed', { status: res.status }))
    );
  }
  return (await res.json()) as EmployeeDetail;
}

/**
 * 存一个员工。新建走 `POST`、改动走 `PUT`，两条路收的是同一份东西。
 *
 * 编号不存在时服务端回 404 而**不顺手新建一个**：人以为自己在改某个岗位的领地，实际改的是
 * 一个刚被凭空建出来的同名岗位，两边的期望当场分岔。
 */
export async function saveEmployee(
  input: EmployeeUpsert,
  options: { create: boolean }
): Promise<EmployeePost> {
  const url = options.create
    ? `${API_BASE_URL}/api/employees`
    : `${API_BASE_URL}/api/employees/${encodeURIComponent(input.member_post_id)}`;
  const res = await fetch(url, {
    method: options.create ? 'POST' : 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(input),
  });
  if (!res.ok) {
    throw new Error(
      await readError(res, i18n.t('employees.errors.saveFailed', { status: res.status }))
    );
  }
  const saved = (await res.json()) as EmployeePost;
  // C2 写后强一致：新建/修改成功立即写穿全局内存缓存，避免切回「新建会话」仍读旧快照。
  useDataStore.getState().upsertEmployee(saved);
  return saved;
}

/**
 * 手动触发一次该员工的巡检记账。
 *
 * `full` 为真时丢掉游标重扫一遍，用于「改过岗位职责、想重新认领」的场合。默认走增量：
 * 指纹没变的资源直接跳过，所以第二次点通常是「新增 0」——那不是没干活，是没活可干。
 *
 * 返回的是巡检结果本身（新增几条、跳了几条），页面不解释它，只拿它当「这一趟跑完了」的
 * 信号，随后重取详情。所以这里给 `unknown`，NEVER 在这一侧另造一份与账本并行的形状。
 */
export async function syncEmployeeLedger(
  memberPostId: string,
  full = true
): Promise<unknown> {
  const res = await fetch(
    `${API_BASE_URL}/api/employees/${encodeURIComponent(memberPostId)}/sync-ledger?full=${
      full ? 'true' : 'false'
    }`,
    { method: 'POST' }
  );
  if (!res.ok) {
    throw new Error(
      await readError(res, i18n.t('employees.errors.syncFailed', { status: res.status }))
    );
  }
  const result = await res.json();
  useDataStore.getState().invalidateEmployees();
  return result;
}

/** 在员工领地里登记一个归档目录。越界由服务端的契约当场拒绝，这一侧不另判一遍。 */
export async function registerEmployeeData(
  memberPostId: string,
  input: { folder_name: string; summary?: string; slot_path?: string }
): Promise<unknown> {
  const res = await fetch(
    `${API_BASE_URL}/api/employees/${encodeURIComponent(memberPostId)}/data`,
    {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(input),
    }
  );
  if (!res.ok) {
    throw new Error(
      await readError(res, i18n.t('employees.errors.dataFailed', { status: res.status }))
    );
  }
  const result = await res.json();
  useDataStore.getState().invalidateEmployees();
  return result;
}

function normalizeEmployeePost(item: EmployeeItem): EmployeePost {
  const post = item as Partial<EmployeePost>;
  return {
    member_post_id: item.member_post_id,
    title: item.title ?? item.member_post_id,
    agent_kernel: item.agent_kernel ?? 'claude',
    description: item.description ?? '',
    work_scope: item.work_scope ?? '',
    cwd: item.cwd ?? '',
    knowledge_domains: item.knowledge_domains ?? [],
    recipes: item.recipes ?? [],
    data_slots: post.data_slots ?? [],
    schedule_ids: post.schedule_ids ?? [],
    active_session_ids: post.active_session_ids ?? [],
    allowed_commands: post.allowed_commands ?? [],
    skills: item.skills,
    color: item.color ?? undefined,
    created_at: post.created_at ?? '',
    updated_at: post.updated_at ?? '',
    last_used_at: item.last_used_at ?? null,
    session_counts: post.session_counts,
    work_summary: post.work_summary ?? item.work_summary,
    data_summary: post.data_summary,
  };
}

let _pickerPrefetchInflight: Promise<void> | null = null;

/**
 * 工作台首屏空闲期静默预热员工轻视图（Singleflight 去重，失败静默不打扰用户）。
 */
export function prefetchEmployeePicker(): Promise<void> {
  if (_pickerPrefetchInflight) return _pickerPrefetchInflight;
  _pickerPrefetchInflight = fetchEmployees({ view: 'picker' })
    .then((list) => {
      useDataStore.getState().setEmployees(list);
    })
    .catch(() => {
      // 预热失败保持静默，由用户真正打开新建会话页时按正式状态机拉取与兜底。
    })
    .finally(() => {
      _pickerPrefetchInflight = null;
    });
  return _pickerPrefetchInflight;
}

/** 测试辅助：重置预热单飞句柄。 */
export function resetEmployeePickerPrefetch(): void {
  _pickerPrefetchInflight = null;
}

export interface UseEmployeeListOptions {
  /** `picker` 走轻视图 + 全局内存 SWR 0ms 直出；`full` 走完整员工页视图。 */
  view?: 'full' | 'picker';
  /** 请求硬超时毫秒数（`picker` 默认 8000ms；0 表示不启用前端硬超时）。 */
  timeoutMs?: number;
}

/**
 * 将后端返回的最新员工本体（含 `avatar` 与 `avatar_resolved`）立即写入全局 store，
 * 让左栏会话列表、会话顶栏、员工卡片三处无需整页刷新即可实时同步。
 */
export function syncEmployeeInStore(updated: EmployeePost): void {
  const store = useDataStore.getState();
  const current = store.employees ?? [];
  const exists = current.some((e) => e.member_post_id === updated.member_post_id);
  const next = exists
    ? current.map((e) =>
        e.member_post_id === updated.member_post_id ? { ...e, ...updated } : e
      )
    : [...current, updated];
  store.setEmployees(next);
}

/** 保存内置 DiceBear Micah 头像选定配置。 */
export async function updateEmployeeAvatarMicah(
  memberPostId: string,
  input: { seed: string; bg_color?: string; palette_id?: string }
): Promise<EmployeePost> {
  const res = await fetch(
    `${API_BASE_URL}/api/employees/${encodeURIComponent(memberPostId)}/avatar`,
    {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ kind: 'micah', ...input }),
    }
  );
  if (!res.ok) {
    throw new Error(
      await readError(res, i18n.t('employees.avatar.errors.saveFailed', { status: res.status }))
    );
  }
  const updated = (await res.json()) as EmployeePost;
  syncEmployeeInStore(updated);
  return updated;
}

/** 保存内置多套风格预设头像（如赛博员工 24 选 1）。 */
export async function updateEmployeeAvatarPreset(
  memberPostId: string,
  input: { pack_id: string; avatar_id: string }
): Promise<EmployeePost> {
  const res = await fetch(
    `${API_BASE_URL}/api/employees/${encodeURIComponent(memberPostId)}/avatar`,
    {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ kind: 'preset', ...input }),
    }
  );
  if (!res.ok) {
    throw new Error(
      await readError(res, i18n.t('employees.avatar.errors.saveFailed', { status: res.status }))
    );
  }
  const updated = (await res.json()) as EmployeePost;
  syncEmployeeInStore(updated);
  return updated;
}

/** 上传本地安全栅格图片（PNG / JPEG / WebP）作为数字员工头像。 */
export async function uploadEmployeeAvatarFile(
  memberPostId: string,
  input: { data_url: string; filename?: string; content_type?: string }
): Promise<EmployeePost> {
  const res = await fetch(
    `${API_BASE_URL}/api/employees/${encodeURIComponent(memberPostId)}/avatar/upload`,
    {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(input),
    }
  );
  if (!res.ok) {
    throw new Error(
      await readError(res, i18n.t('employees.avatar.errors.uploadFailed', { status: res.status }))
    );
  }
  const updated = (await res.json()) as EmployeePost;
  syncEmployeeInStore(updated);
  return updated;
}

/** 一键恢复为确定性默认 Micah 头像（服务端自动清理旧上传文件）。 */
export async function resetEmployeeAvatar(memberPostId: string): Promise<EmployeePost> {
  const res = await fetch(
    `${API_BASE_URL}/api/employees/${encodeURIComponent(memberPostId)}/avatar`,
    {
      method: 'DELETE',
    }
  );
  if (!res.ok) {
    throw new Error(
      await readError(res, i18n.t('employees.avatar.errors.resetFailed', { status: res.status }))
    );
  }
  const updated = (await res.json()) as EmployeePost;
  syncEmployeeInStore(updated);
  return updated;
}

export interface EmployeeListState {
  employees: EmployeePost[];
  summary?: EmployeesGlobalSummary | null;
  loading: boolean;
  loaded: boolean;
  error: string | null;
  timedOut: boolean;
  /** 立刻重取一次，给刷新按钮与存完之后的收尾用。 */
  reload: () => void;
}

/**
 * 清单只在页面看得见时取。
 *
 * `enabled` 关掉时不发请求——页面被宿主藏起来时没人看，占着服务端没有意义（与
 * `useAutoRefresh` 的判据同一条）。
 *
 * `view: 'picker'` 模式直接消费 `useDataStore` 全局内存缓存：
 * - 命中热缓存时 0ms 同步直出，后台静默 SWR 复核（失败/超时不回退、不覆盖缓存）；
 * - 冷启动无缓存时进入 pending，支持硬超时（默认 8000ms）、AbortController 与单调请求序号防竞态。
 */
export function useEmployeeList(
  enabled = true,
  options?: UseEmployeeListOptions
): EmployeeListState {
  const view = options?.view ?? 'full';
  const timeoutMs = options?.timeoutMs ?? (view === 'picker' ? 8000 : 0);

  const storeEmployees = useDataStore((s) => s.employees);
  const storeLoaded = useDataStore((s) => Boolean(s.employeesLoaded));

  const normalizedStoreEmployees = useMemo<EmployeePost[]>(
    () => (view === 'picker' && storeLoaded ? storeEmployees.map(normalizeEmployeePost) : []),
    [view, storeLoaded, storeEmployees]
  );

  const [fullEmployees, setFullEmployees] = useState<EmployeePost[]>([]);
  const [fullSummary, setFullSummary] = useState<EmployeesGlobalSummary | null>(null);
  const [loading, setLoading] = useState(false);
  const [loaded, setLoaded] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [timedOut, setTimedOut] = useState(false);
  const [nonce, setNonce] = useState(0);
  const reqSeqRef = useRef(0);

  const reload = useCallback(() => {
    setError(null);
    setTimedOut(false);
    setLoading(true);
    setNonce((n) => n + 1);
  }, []);

  useEffect(() => {
    if (!enabled) return;

    const seq = ++reqSeqRef.current;
    const controller = new AbortController();
    let settled = false;
    let timerId: number | null = null;

    const isWarmPicker = view === 'picker' && Boolean(useDataStore.getState().employeesLoaded);
    if (!isWarmPicker) {
      setLoading(true);
      setError(null);
      setTimedOut(false);
    }

    if (timeoutMs > 0) {
      timerId = window.setTimeout(() => {
        if (settled || seq !== reqSeqRef.current) return;
        settled = true;
        controller.abort();
        // 热缓存后台 SWR 超时不回退、不报错；仅冷启动无缓存时进入 error-timeout。
        if (!(view === 'picker' && Boolean(useDataStore.getState().employeesLoaded))) {
          setError(i18n.t('workbench.newSession.employeeLoadTimeoutTitle'));
          setTimedOut(true);
          setLoading(false);
        }
      }, timeoutMs);
    }

    fetchEmployeesWithSummary({ view, signal: controller.signal })
      .then((res) => {
        if (settled || seq !== reqSeqRef.current) return;
        settled = true;
        if (timerId !== null) window.clearTimeout(timerId);
        useDataStore.getState().setEmployees(res.employees);
        if (view === 'full') {
          setFullEmployees(res.employees);
          setFullSummary(res.summary);
        }
        setLoaded(true);
        setError(null);
        setTimedOut(false);
        setLoading(false);
      })
      .catch((e: unknown) => {
        if (settled || seq !== reqSeqRef.current) return;
        settled = true;
        if (timerId !== null) window.clearTimeout(timerId);
        // 热缓存后台 SWR 失败静默忽略，严禁覆盖已有员工列表或退回错误卡。
        if (view === 'picker' && Boolean(useDataStore.getState().employeesLoaded)) {
          return;
        }
        // 取不到就明说取不到，NEVER 退回一份空清单——空清单在页面上是「本机没有员工」，
        // 而真相是这一趟没问着，两句话人分不出来。
        setError(e instanceof Error ? e.message : i18n.t('employees.errors.listFailedPlain'));
        setTimedOut(false);
        setLoading(false);
      });

    return () => {
      settled = true;
      if (timerId !== null) window.clearTimeout(timerId);
      controller.abort();
    };
  }, [enabled, nonce, view, timeoutMs]);

  if (view === 'picker') {
    if (storeLoaded) {
      return {
        employees: normalizedStoreEmployees,
        loading: false,
        loaded: true,
        error: null,
        timedOut: false,
        reload,
      };
    }
    // 冷启动首帧（enabled 且尚未拿到结果/错误）即视为 pending，防止首帧误判成空态。
    const effectiveLoading = enabled ? loading || (!error && !timedOut) : false;
    return {
      employees: [],
      loading: effectiveLoading,
      loaded: false,
      error,
      timedOut,
      reload,
    };
  }

  return {
    employees: fullEmployees,
    summary: fullSummary,
    loading,
    loaded,
    error,
    timedOut,
    reload,
  };
}
