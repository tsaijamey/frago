/**
 * Remote Assist（「远程协助」· `/api/assist/*`）前端唯一取数与自愈状态 Hook。
 *
 * `Bug-R8` 根因修复清单（PM-RELEASE-20261228-SOCIAL-ASSIST-1）：
 * 1. 页面活跃态与标签可见态双门控：仅当 `isActivePage === true` 且 `document.visibilityState === 'visible'`
 *    时运行 15s 轮询与响应 `TEAM_PEER_ACTIVITY` 唤醒；切走页面或切后台立即暂停，切回时补拉一次；
 * 2. 在途去重（in-flight dedup）：轮询定时器与 WebSocket 通知绝不叠加并发请求；
 * 3. `AbortController` + 请求序号防串流：切换协助码或卸载组件时立即中止旧请求并丢弃过期响应；
 * 4. 失效码自动熔断停轮询：当后端 `relay_health === 'expired_or_invalid'`，或中继返回 `bad_code`（404）/
 *    `status.exists === false` 时立即标记 `expiredOrInvalid = true` 并停止所有后续轮询与 WS 触发，
 *    交由页面展示「协助码已过期或失效」红色自愈横幅与「结束并清理」一键出口。
 */

import { useCallback, useEffect, useRef, useState } from 'react';
import { MessageType, getWebSocketClient } from '@/api/websocket';
import { mergePushed, type WorkbenchRecord } from '@/hooks/useWorkbenchRecords';
import {
  isRelayHealthExpired,
  projectRemoteAssistBinding,
  type RelayLinkHealthState,
  type RemoteAssistBindingProjection,
  type RemoteAssistRole,
} from '@/ontology/readonlyProjection';
import type { RequestRules } from '@/components/vibeTeaming/teamRequest';

const API_BASE_URL = import.meta.env.VITE_API_URL || '';

/** 本机参加的一场远程协助（经前端轻本体 `projectRemoteAssistBinding` 投影）。 */
export type TeamBinding = RemoteAssistBindingProjection;

export interface TeamState {
  member: string;
  configured: boolean;
  relay_url: string;
  prefix: string;
  interval_seconds: number;
  /** 新契约主字段与旧字段同步投影，保证新老消费方口径一致。 */
  assists: TeamBinding[];
  teams: TeamBinding[];
  /** 本机主人给自己的代理定的「对方操作权限」。 */
  request_rules?: RequestRules;
}

/** 中继那边对这个 10 位协助码的在线状态。 */
export interface TeamStatus {
  exists: boolean;
  both_joined?: boolean;
  side: 'A' | 'B' | null;
  assist_role?: RemoteAssistRole;
  peer_present: boolean;
  inbox: number;
  peer_inbox: number;
  relay_health?: RelayLinkHealthState;
  /**
   * 被协助方给本机代理定的权限设置，由对方每轮同步带给中继。
   * 未同步时界面标注「默认策略」，绝不冒充对方设置。
   */
  peer_rules?: RequestRules;
}

/** 远程协助轮询间隔（仅活跃可见且未熔断时运行）。 */
export const PEER_POLL_MS = 15_000;

/** 首屏拉取与单次增量追平的窗口大小。 */
export const PEER_PAGE_SIZE = 200;

/** 一次失败属于哪一类。与后端受控枚举一一对应。 */
export type TeamTrouble = 'bad_code' | 'relay_down' | 'busy';

/** 结构化远程协助错误：界面严格按 `trouble` 枚举分支，不猜中文报错字眼。 */
export class TeamError extends Error {
  readonly trouble: TeamTrouble;
  readonly status: number;

  constructor(message: string, trouble: TeamTrouble, status = 400) {
    super(message);
    this.name = 'TeamError';
    this.trouble = trouble;
    this.status = status;
  }
}

function isAbortError(err: unknown): boolean {
  return (
    (err instanceof DOMException && err.name === 'AbortError') ||
    (err instanceof Error && err.name === 'AbortError')
  );
}

async function readJson<T>(path: string, init?: RequestInit): Promise<T> {
  const res = await fetch(`${API_BASE_URL}${path}`, {
    headers: { 'Content-Type': 'application/json' },
    ...init,
  });
  const body = await res.json().catch(() => null);
  if (!res.ok) {
    const raw = body && typeof body === 'object' ? (body as { detail?: unknown }).detail : null;
    const said =
      typeof raw === 'string'
        ? raw
        : (raw as { detail?: string } | null)?.detail ||
          (body as { detail?: string } | null)?.detail;
    const rawTrouble =
      (raw as { trouble?: TeamTrouble } | null)?.trouble ??
      (body as { trouble?: TeamTrouble } | null)?.trouble;
    const inferredTrouble: TeamTrouble =
      rawTrouble ??
      (res.status === 404 ? 'bad_code' : res.status === 429 ? 'busy' : 'relay_down');
    throw new TeamError(
      typeof said === 'string' && said ? said : `HTTP ${res.status}`,
      inferredTrouble,
      res.status
    );
  }
  return body as T;
}

function normalizeTeamState(raw: Record<string, unknown> | null | undefined): TeamState {
  const obj = raw && typeof raw === 'object' ? raw : {};
  const listRaw = Array.isArray(obj.assists)
    ? obj.assists
    : Array.isArray(obj.pairs)
      ? obj.pairs
      : Array.isArray(obj.teams)
        ? obj.teams
        : [];
  const projected = listRaw
    .map((item) => projectRemoteAssistBinding(item as Record<string, unknown>))
    .filter((item): item is TeamBinding => item !== null);
  return {
    member: typeof obj.member === 'string' ? obj.member : '',
    configured: obj.configured !== false,
    relay_url: typeof obj.relay_url === 'string' ? obj.relay_url : '',
    prefix: typeof obj.prefix === 'string' ? obj.prefix : '',
    interval_seconds:
      typeof obj.interval_seconds === 'number' && Number.isFinite(obj.interval_seconds)
        ? obj.interval_seconds
        : 15,
    assists: projected,
    teams: projected,
    request_rules: obj.request_rules as RequestRules | undefined,
  };
}

export interface UseTeamStateOptions {
  /** 远程协助页是否处于当前展示页（默认 true 以兼容独立单测）。 */
  isActivePage?: boolean;
}

/** 本机这一侧的远程协助状态（不联网，按页面活跃态 + 标签可见态节制刷新）。 */
export function useTeamState(options?: UseTeamStateOptions) {
  const isActivePage = options?.isActivePage ?? true;
  const [state, setState] = useState<TeamState | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);

  const inFlightRef = useRef(false);
  const abortRef = useRef<AbortController | null>(null);
  const mountedRef = useRef(true);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      abortRef.current?.abort();
    };
  }, []);

  const reload = useCallback(async (opts?: { force?: boolean }) => {
    if (inFlightRef.current && !opts?.force) return;
    if (opts?.force) {
      abortRef.current?.abort();
    }
    const controller = new AbortController();
    abortRef.current = controller;
    inFlightRef.current = true;
    try {
      const raw = await readJson<Record<string, unknown>>('/api/assist', {
        signal: controller.signal,
      });
      if (!mountedRef.current || controller.signal.aborted) return;
      setState(normalizeTeamState(raw));
      setError(null);
    } catch (err) {
      if (isAbortError(err) || !mountedRef.current) return;
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      if (abortRef.current === controller) {
        inFlightRef.current = false;
      }
      if (mountedRef.current) {
        setLoading(false);
      }
    }
  }, []);

  useEffect(() => {
    if (!isActivePage) return;
    void reload();

    const timer = window.setInterval(() => {
      if (typeof document !== 'undefined' && document.visibilityState !== 'visible') return;
      void reload();
    }, PEER_POLL_MS);

    const onVisibility = () => {
      if (typeof document !== 'undefined' && document.visibilityState === 'visible') {
        void reload();
      }
    };
    if (typeof document !== 'undefined') {
      document.addEventListener('visibilitychange', onVisibility);
    }

    return () => {
      window.clearInterval(timer);
      if (typeof document !== 'undefined') {
        document.removeEventListener('visibilitychange', onVisibility);
      }
    };
  }, [isActivePage, reload]);

  return { state, error, loading, reload };
}

export interface UsePeerRecordsOptions {
  /** 远程协助页是否处于当前展示页（默认 true）。 */
  isActivePage?: boolean;
  /** 本机状态带回的链路健康态；一旦为 `expired_or_invalid` 立即停轮询。 */
  relayHealth?: RelayLinkHealthState;
}

/**
 * 对方那一列：中继上存着的、对方会话的记录。
 *
 * 内建完整 `Bug-R8` 根因自愈机制：
 * - 页面失活 / 标签不可见自动暂停 15s 轮询与 WS 拉取；
 * - 在途去重防止并发叠放；
 * - 切码或卸载自动 `AbortController.abort()` 并丢弃过期返回；
 * - 命中 `expired_or_invalid` 或 404 `bad_code` 立即熔断停轮询，零持续报错。
 */
export function usePeerRecords(code: string | null, options?: UsePeerRecordsOptions) {
  const isActivePage = options?.isActivePage ?? true;
  const relayHealth = options?.relayHealth ?? 'connected';
  const backendExpired = isRelayHealthExpired(relayHealth);

  const [records, setRecords] = useState<WorkbenchRecord[]>([]);
  const [status, setStatus] = useState<TeamStatus | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [trouble, setTrouble] = useState<TeamTrouble | null>(null);
  const [localExpired, setLocalExpired] = useState(false);
  const [loading, setLoading] = useState(false);

  const belongsTo = useRef<string | null>(null);
  const activeCodeRef = useRef<string | null>(code);
  const recordsRef = useRef<WorkbenchRecord[]>([]);
  const inFlightRef = useRef(false);
  const abortRef = useRef<AbortController | null>(null);
  const reqIdRef = useRef(0);
  const mountedRef = useRef(true);

  activeCodeRef.current = code;
  const expiredOrInvalid = backendExpired || localExpired;

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      abortRef.current?.abort();
    };
  }, []);

  // 协助码变化时立即中止上一场请求并清零状态，防止跨协助串流
  useEffect(() => {
    abortRef.current?.abort();
    inFlightRef.current = false;
    setLocalExpired(false);
    setTrouble(null);
    setError(null);
    if (!code) {
      recordsRef.current = [];
      belongsTo.current = null;
      setRecords([]);
      setStatus(null);
      setLoading(false);
    }
  }, [code]);

  // 页面失活或触发断开协助时立即中止在途对端拉取，防止断开窗口内并发产生 400
  useEffect(() => {
    if (!isActivePage) {
      abortRef.current?.abort();
      inFlightRef.current = false;
    }
  }, [isActivePage]);

  const reload = useCallback(
    async (opts?: { force?: boolean }) => {
      if (!code) {
        recordsRef.current = [];
        setRecords([]);
        setStatus(null);
        belongsTo.current = null;
        return;
      }
      if (!opts?.force && (backendExpired || localExpired)) {
        return;
      }
      if (inFlightRef.current && !opts?.force) {
        return;
      }
      if (opts?.force) {
        abortRef.current?.abort();
        setLocalExpired(false);
        setTrouble(null);
      }

      const controller = new AbortController();
      abortRef.current = controller;
      inFlightRef.current = true;
      const myReqId = (reqIdRef.current += 1);
      const targetCode = code;

      const isInitial = belongsTo.current !== targetCode || recordsRef.current.length === 0;
      if (belongsTo.current !== targetCode) {
        recordsRef.current = [];
      }
      if (isInitial) {
        setLoading(true);
      }

      try {
        const encoded = encodeURIComponent(targetCode);
        const current = recordsRef.current;
        const lastSeq = current.length > 0 ? current[current.length - 1].seq : null;
        const recordsUrl =
          lastSeq !== null
            ? `/api/assist/${encoded}/records?limit=${PEER_PAGE_SIZE}&after_seq=${Math.max(0, lastSeq - 1)}`
            : `/api/assist/${encoded}/records?limit=${PEER_PAGE_SIZE}`;

        const [gotRecords, gotStatus] = await Promise.all([
          readJson<{ records: WorkbenchRecord[] }>(recordsUrl, { signal: controller.signal }),
          readJson<TeamStatus>(`/api/assist/${encoded}/status`, { signal: controller.signal }),
        ]);

        if (
          !mountedRef.current ||
          controller.signal.aborted ||
          reqIdRef.current !== myReqId ||
          activeCodeRef.current !== targetCode
        ) {
          return;
        }

        const incoming = gotRecords.records || [];
        const next =
          lastSeq !== null
            ? incoming.length > 0
              ? mergePushed(current, incoming)
              : current
            : incoming;
        belongsTo.current = targetCode;
        recordsRef.current = next;
        setRecords(next);
        setStatus(gotStatus);
        setError(null);
        setTrouble(null);

        if (gotStatus.exists === false || isRelayHealthExpired(gotStatus.relay_health)) {
          setLocalExpired(true);
          setTrouble('bad_code');
        }
      } catch (err) {
        if (
          isAbortError(err) ||
          !mountedRef.current ||
          reqIdRef.current !== myReqId ||
          activeCodeRef.current !== targetCode
        ) {
          return;
        }
        const kind: TeamTrouble = err instanceof TeamError ? err.trouble : 'relay_down';
        setTrouble(kind);
        setError(err instanceof Error ? err.message : String(err));
        if (kind === 'bad_code') {
          // 命中 404 / 过期失效码：立即熔断，停止所有后续自动轮询
          setLocalExpired(true);
        }
      } finally {
        if (abortRef.current === controller) {
          inFlightRef.current = false;
        }
        if (isInitial && mountedRef.current && reqIdRef.current === myReqId) {
          setLoading(false);
        }
      }
    },
    [code, backendExpired, localExpired]
  );

  useEffect(() => {
    if (!code || !isActivePage || expiredOrInvalid) return;

    void reload();

    const timer = window.setInterval(() => {
      if (typeof document !== 'undefined' && document.visibilityState !== 'visible') return;
      void reload();
    }, PEER_POLL_MS);

    const onVisibility = () => {
      if (typeof document !== 'undefined' && document.visibilityState === 'visible') {
        void reload();
      }
    };
    if (typeof document !== 'undefined') {
      document.addEventListener('visibilitychange', onVisibility);
    }

    const unsub = getWebSocketClient().on(MessageType.TEAM_PEER_ACTIVITY, (message) => {
      if (typeof document !== 'undefined' && document.visibilityState !== 'visible') return;
      const data = message.data as { code?: string } | undefined;
      if (data?.code === code) void reload();
    });

    return () => {
      window.clearInterval(timer);
      if (typeof document !== 'undefined') {
        document.removeEventListener('visibilitychange', onVisibility);
      }
      unsub();
    };
  }, [code, isActivePage, expiredOrInvalid, reload]);

  return {
    records: belongsTo.current === code ? records : [],
    status: belongsTo.current === code ? status : null,
    error,
    trouble,
    expiredOrInvalid,
    loading,
    reload,
  };
}

export async function openTeam(sessionId: string): Promise<{ code: string; side: string }> {
  return readJson('/api/assist/open', {
    method: 'POST',
    body: JSON.stringify({ session_id: sessionId }),
  });
}

export async function joinTeam(
  code: string,
  sessionId: string
): Promise<{ code: string; side: string }> {
  return readJson('/api/assist/join', {
    method: 'POST',
    body: JSON.stringify({ code, session_id: sessionId }),
  });
}

/** 中继那边知不知道这次断开。两种都算断开成功。 */
export type LeaveReach = 'done' | 'local-only';

/** 立即断开一场远程协助（本机侧必成功清理，彻底解除失效码死循环）。 */
export async function leaveTeam(code: string): Promise<LeaveReach> {
  const got = await readJson<{ reach?: LeaveReach }>(
    `/api/assist/${encodeURIComponent(code)}/leave`,
    { method: 'POST' }
  );
  return got?.reach ?? 'done';
}

/** 往对方会话下发一条协助操作指令。 */
export async function sendToPeer(code: string, text: string): Promise<string> {
  const got = await readJson<{ message_id?: string }>(
    `/api/assist/${encodeURIComponent(code)}/send`,
    {
      method: 'POST',
      body: JSON.stringify({ text, note: '' }),
    }
  );
  return got?.message_id ?? '';
}

/** 改本机「对方可以怎么操作我的 Frago」。不联网，下一轮同步对方即可看到。 */
export async function saveRequestRules(rules: RequestRules): Promise<RequestRules> {
  const got = await readJson<{ request_rules: RequestRules }>('/api/assist/request-rules', {
    method: 'PUT',
    body: JSON.stringify(rules),
  });
  return got.request_rules;
}

/** 核实本机会话里一条协助指令的来路。 */
export async function verifyRelayed(code: string, messageId: string): Promise<boolean> {
  const got = await readJson<{ genuine?: boolean }>(
    `/api/assist/${encodeURIComponent(code)}/verify?message=${encodeURIComponent(messageId)}`
  );
  return got?.genuine === true;
}
