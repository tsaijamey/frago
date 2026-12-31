/**
 * useModelEfficiency — Read-only projection & controlled refresh hook for Settings ▸ Models & Efficiency.
 *
 * 严格遵守轻本体与四层工程纪律：
 * - 状态层绝不硬编码任何中文/英文面向用户的提示文案，只存储结构化状态枚举与错误码；
 * - 所有快照写入均过 acceptMonotonicReadonlySnapshot 单调水标闸门，拦截慢 HTTP 回包倒退；
 * - 榜单条目强制过 partitionModelRankingItems，未订阅官方模型/缺密钥/退役 workbuddy/ASR 物理隔离；
 * - 单行 Harness 重试走 mergeHarnessSubscriptionItems 局部合并，单行超时不拖垮其余行；
 * - 刷新失败严格保留上次成功快照（SWR），不清空当前页面；
 * - 仅在组件挂载期间监听 WebSocket 广播，卸载自动注销，零常驻轮询。
 */

import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  clearModelRankingQuotaSignals,
  getConnections,
  getHarnessSubscriptions,
  getModelRankings,
  getModelRankingStatus,
  recheckProxyAdvisory,
  refreshHarnessSubscriptions,
  refreshModelRankings,
} from '@/api/client';
import { getWebSocketClient, MessageType } from '@/api/websocket';
import type {
  ClearQuotaSignalsRequest,
  ConnectionsResponse,
  HarnessSubscriptionItem,
  HarnessSubscriptionsResponse,
  ModelRankingItem,
  ModelRankingsResponse,
  ModelRankingStatusResponse,
  ModelRankingUnavailableItem,
  ProxyPathAdvisorySnapshot,
} from '@/types/api';
import {
  acceptMonotonicReadonlySnapshot,
  isHarnessDisabled,
  isHarnessOfficiallySubscribed,
  isHarnessProbeDegraded,
  mergeHarnessSubscriptionItems,
  normalizeProxyPathAdvisorySnapshot,
  partitionModelRankingItems,
  projectModelRoutingLamp,
  projectProxyPathAdvisory,
  sanitizeDiagnosticText,
  sanitizeEndpointHost,
  sanitizeMaskedApiKey,
  shouldShowSettingsProxyBadge,
  type ModelRoutingLampProjectionState,
  type ModelRoutingMode,
  type ReadonlySnapshotWatermark,
} from '@/ontology/readonlyProjection';

export type ModelEfficiencyErrorCode =
  | 'load_failed'
  | 'refresh_failed'
  | 'poll_timeout'
  | 'probe_failed'
  | 'clear_cooldown_failed'
  | 'proxy_recheck_failed';

export interface CooldownClearFeedback {
  clearedCount: number;
  stillTightOrFallback: boolean;
  mode: ModelRoutingMode | null;
  at: number;
}

const POLL_INTERVAL_MS = 2_500;
const POLL_MAX_ATTEMPTS = 36; // ~90s bounded ceiling

export interface UseModelEfficiencyResult {
  loading: boolean;
  refreshing: boolean;
  probingHarnesses: ReadonlySet<string>;
  clearingSignalKeys: ReadonlySet<string>;
  recheckingProxyAdvisory: boolean;
  initialLoadErrorCode: ModelEfficiencyErrorCode | null;
  refreshErrorCode: ModelEfficiencyErrorCode | null;
  cooldownErrorCode: ModelEfficiencyErrorCode | null;
  cooldownClearFeedback: CooldownClearFeedback | null;
  proxyAdvisoryErrorCode: ModelEfficiencyErrorCode | null;
  harnessErrorCodes: Record<string, ModelEfficiencyErrorCode>;
  refreshCompletedAt: number | null;
  refreshStatus: ModelRankingStatusResponse | null;
  subscriptions: HarnessSubscriptionsResponse | null;
  rankings: ModelRankingsResponse | null;
  routingLamp: ModelRoutingLampProjectionState | null;
  proxyAdvisory: ProxyPathAdvisorySnapshot | null;
  proxyAdvisoryShowBadge: boolean;
  disabledHarnesses: string[];
  connections: ConnectionsResponse | null;
  readyItems: ModelRankingItem[];
  unavailableItems: ModelRankingUnavailableItem[];
  activeModelCount: number;
  externalHarnesses: HarnessSubscriptionItem[];
  builtinHarness: HarnessSubscriptionItem | null;
  subscribedCount: number;
  degradedHarnesses: HarnessSubscriptionItem[];
  isZeroConfig: boolean;
  isAllUnsubscribed: boolean;
  reloadAll: () => Promise<void>;
  triggerFullRefresh: () => Promise<void>;
  retryHarnessProbe: (agentType?: string) => Promise<void>;
  clearQuotaSignals: (target?: ClearQuotaSignalsRequest) => Promise<void>;
  recheckProxy: () => Promise<void>;
  dismissRefreshNotice: () => void;
  dismissCooldownNotice: () => void;
  dismissProxyAdvisoryNotice: () => void;
}

function sanitizeConnectionsSnapshot(raw: ConnectionsResponse): ConnectionsResponse {
  return {
    ...raw,
    connections: (raw.connections ?? []).map((profile) => ({
      ...profile,
      api_key_masked: sanitizeMaskedApiKey(profile.api_key_masked).masked,
      url: profile.url ? sanitizeEndpointHost(profile.url) : profile.url,
    })),
  };
}

function sanitizeSubscriptionsPayload(
  raw: HarnessSubscriptionsResponse,
): HarnessSubscriptionsResponse {
  return {
    ...raw,
    harnesses: mergeHarnessSubscriptionItems([], raw.harnesses ?? [], false),
  };
}

export function useModelEfficiency(): UseModelEfficiencyResult {
  const [loading, setLoading] = useState(true);
  const [refreshing, setRefreshing] = useState(false);
  const [probingHarnesses, setProbingHarnesses] = useState<Set<string>>(() => new Set());
  const [clearingSignalKeys, setClearingSignalKeys] = useState<Set<string>>(() => new Set());
  const [recheckingProxyAdvisory, setRecheckingProxyAdvisory] = useState(false);
  const [initialLoadErrorCode, setInitialLoadErrorCode] =
    useState<ModelEfficiencyErrorCode | null>(null);
  const [refreshErrorCode, setRefreshErrorCode] =
    useState<ModelEfficiencyErrorCode | null>(null);
  const [cooldownErrorCode, setCooldownErrorCode] =
    useState<ModelEfficiencyErrorCode | null>(null);
  const [cooldownClearFeedback, setCooldownClearFeedback] =
    useState<CooldownClearFeedback | null>(null);
  const [proxyAdvisoryErrorCode, setProxyAdvisoryErrorCode] =
    useState<ModelEfficiencyErrorCode | null>(null);
  const [harnessErrorCodes, setHarnessErrorCodes] = useState<
    Record<string, ModelEfficiencyErrorCode>
  >({});
  const [refreshCompletedAt, setRefreshCompletedAt] = useState<number | null>(null);
  const [refreshStatus, setRefreshStatus] = useState<ModelRankingStatusResponse | null>(null);

  const [subscriptions, setSubscriptions] = useState<HarnessSubscriptionsResponse | null>(null);
  const [rankings, setRankings] = useState<ModelRankingsResponse | null>(null);
  const [connections, setConnections] = useState<ConnectionsResponse | null>(null);
  const [proxyAdvisoryRaw, setProxyAdvisoryRaw] = useState<ProxyPathAdvisorySnapshot | null>(null);

  const mountedRef = useRef(true);
  const subscriptionsRef = useRef<HarnessSubscriptionsResponse | null>(null);
  const rankingsRef = useRef<ModelRankingsResponse | null>(null);
  const proxyAdvisoryRef = useRef<ProxyPathAdvisorySnapshot | null>(null);
  const subWatermarkRef = useRef<ReadonlySnapshotWatermark | null>(null);
  const rankWatermarkRef = useRef<ReadonlySnapshotWatermark | null>(null);
  const advisoryWatermarkRef = useRef<ReadonlySnapshotWatermark | null>(null);
  const refreshingRef = useRef(false);
  const recheckingProxyRef = useRef(false);
  const probingRef = useRef<Set<string>>(new Set());
  const clearingRef = useRef<Set<string>>(new Set());
  const pollTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const pollAttemptsRef = useRef(0);

  const stopPolling = useCallback(() => {
    if (pollTimerRef.current !== null) {
      clearTimeout(pollTimerRef.current);
      pollTimerRef.current = null;
    }
    pollAttemptsRef.current = 0;
  }, []);

  const commitSubscriptions = useCallback(
    (incoming: HarnessSubscriptionsResponse, isPartialTarget = false): boolean => {
      const sanitized = sanitizeSubscriptionsPayload(incoming);
      const current = subscriptionsRef.current;

      const nextPayload: HarnessSubscriptionsResponse =
        isPartialTarget && current
          ? {
              ...current,
              ...sanitized,
              harnesses: mergeHarnessSubscriptionItems(
                current.harnesses,
                sanitized.harnesses,
                true,
              ),
            }
          : sanitized;

      const decision = acceptMonotonicReadonlySnapshot(
        subWatermarkRef.current,
        current,
        {
          serverBootId: incoming.server_boot_id,
          rev: incoming.probe_rev,
          payload: nextPayload,
        },
      );
      if (!decision.accepted) {
        return false;
      }
      subWatermarkRef.current = decision.watermark;
      subscriptionsRef.current = decision.payload;
      if (mountedRef.current) {
        setSubscriptions(decision.payload);
      }
      return true;
    },
    [],
  );

  const commitProxyAdvisory = useCallback((incoming: unknown): boolean => {
    const normalized = normalizeProxyPathAdvisorySnapshot(incoming);
    if (!normalized) return false;
    const decision = acceptMonotonicReadonlySnapshot(
      advisoryWatermarkRef.current,
      proxyAdvisoryRef.current,
      {
        serverBootId: normalized.server_boot_id,
        rev: normalized.advisory_rev,
        payload: normalized,
      },
    );
    if (!decision.accepted) {
      return false;
    }
    advisoryWatermarkRef.current = decision.watermark;
    proxyAdvisoryRef.current = decision.payload;
    if (mountedRef.current) {
      setProxyAdvisoryRaw(decision.payload);
    }
    return true;
  }, []);

  const commitRankings = useCallback(
    (incoming: ModelRankingsResponse): boolean => {
      if (incoming.proxy_advisory !== undefined) {
        commitProxyAdvisory(incoming.proxy_advisory);
      }
      const decision = acceptMonotonicReadonlySnapshot(
        rankWatermarkRef.current,
        rankingsRef.current,
        {
          serverBootId: incoming.server_boot_id,
          rev: incoming.ranking_rev,
          payload: incoming,
        },
      );
      if (!decision.accepted) {
        return false;
      }
      rankWatermarkRef.current = decision.watermark;
      rankingsRef.current = decision.payload;
      if (mountedRef.current) {
        setRankings(decision.payload);
      }
      return true;
    },
    [commitProxyAdvisory],
  );

  const fetchAllSnapshots = useCallback(
    async (isInitial: boolean) => {
      if (isInitial && mountedRef.current) {
        setLoading(true);
        setInitialLoadErrorCode(null);
      }

      const [subRes, rankRes, connRes] = await Promise.allSettled([
        getHarnessSubscriptions(),
        getModelRankings(),
        getConnections(),
      ]);

      if (!mountedRef.current) return;

      let anySucceeded = false;
      if (subRes.status === 'fulfilled') {
        commitSubscriptions(subRes.value, false);
        anySucceeded = true;
      }
      if (rankRes.status === 'fulfilled') {
        commitRankings(rankRes.value);
        if (rankRes.value.refreshing) {
          refreshingRef.current = true;
          setRefreshing(true);
        }
        anySucceeded = true;
      }
      if (connRes.status === 'fulfilled') {
        if (connRes.value.proxy_advisory !== undefined) {
          commitProxyAdvisory(connRes.value.proxy_advisory);
        }
        setConnections(sanitizeConnectionsSnapshot(connRes.value));
        anySucceeded = true;
      }

      if (isInitial) {
        setLoading(false);
        if (!anySucceeded && !subscriptionsRef.current && !rankingsRef.current) {
          setInitialLoadErrorCode('load_failed');
        }
      }
    },
    [commitProxyAdvisory, commitRankings, commitSubscriptions],
  );

  const scheduleStatusPoll = useCallback(() => {
    stopPolling();

    const tick = async () => {
      if (!mountedRef.current || !refreshingRef.current) return;
      pollAttemptsRef.current += 1;
      try {
        const st = await getModelRankingStatus();
        if (!mountedRef.current) return;
        setRefreshStatus({
          ...st,
          error_message: st.error_message
            ? sanitizeDiagnosticText(st.error_message, 200)
            : st.error_message,
        });

        if (st.status === 'completed' || st.status === 'partial' || st.status === 'idle') {
          stopPolling();
          await fetchAllSnapshots(false);
          if (!mountedRef.current) return;
          refreshingRef.current = false;
          setRefreshing(false);
          setRefreshErrorCode(null);
          setRefreshCompletedAt(Date.now());
          return;
        }
        if (st.status === 'failed') {
          stopPolling();
          refreshingRef.current = false;
          setRefreshing(false);
          // SWR preservation: keep existing rankings & subscriptions intact
          setRefreshErrorCode('refresh_failed');
          return;
        }
      } catch {
        // Transient status poll error: keep polling within bounded ceiling
      }

      if (pollAttemptsRef.current >= POLL_MAX_ATTEMPTS) {
        stopPolling();
        if (mountedRef.current) {
          refreshingRef.current = false;
          setRefreshing(false);
          setRefreshErrorCode('poll_timeout');
        }
        return;
      }

      pollTimerRef.current = setTimeout(() => {
        void tick();
      }, POLL_INTERVAL_MS);
    };

    pollTimerRef.current = setTimeout(() => {
      void tick();
    }, POLL_INTERVAL_MS);
  }, [fetchAllSnapshots, stopPolling]);

  const reloadAll = useCallback(async () => {
    await fetchAllSnapshots(true);
  }, [fetchAllSnapshots]);

  const triggerFullRefresh = useCallback(async () => {
    if (refreshingRef.current) return;
    refreshingRef.current = true;
    setRefreshing(true);
    setRefreshErrorCode(null);
    setRefreshCompletedAt(null);

    try {
      const resp = await refreshModelRankings({ include_endpoint_probe: true });
      if (!mountedRef.current) return;

      if (resp.status === 'completed' || resp.status === 'partial') {
        await fetchAllSnapshots(false);
        if (!mountedRef.current) return;
        refreshingRef.current = false;
        setRefreshing(false);
        setRefreshCompletedAt(Date.now());
      } else if (resp.status === 'failed') {
        refreshingRef.current = false;
        setRefreshing(false);
        setRefreshErrorCode('refresh_failed');
      } else {
        // Accepted / running in background: bounded poll + WS wakeup
        scheduleStatusPoll();
      }
    } catch {
      if (!mountedRef.current) return;
      refreshingRef.current = false;
      setRefreshing(false);
      // SWR preservation: NEVER wipe existing rankings/subscriptions
      setRefreshErrorCode('refresh_failed');
    }
  }, [fetchAllSnapshots, scheduleStatusPoll]);

  const retryHarnessProbe = useCallback(
    async (agentType?: string) => {
      const lockKey = agentType ?? '__all__';
      if (probingRef.current.has(lockKey)) return;

      const nextSet = new Set(probingRef.current);
      nextSet.add(lockKey);
      probingRef.current = nextSet;
      setProbingHarnesses(new Set(nextSet));

      if (agentType) {
        setHarnessErrorCodes((prev) => {
          if (!(agentType in prev)) return prev;
          const copy = { ...prev };
          delete copy[agentType];
          return copy;
        });
      }

      try {
        const res = await refreshHarnessSubscriptions({
          harnesses: agentType ? [agentType] : null,
          wait: true,
        });
        if (!mountedRef.current) return;

        if (res && Array.isArray(res.harnesses)) {
          commitSubscriptions(res, Boolean(agentType));
        } else {
          // Backend returned async ack; refetch latest snapshot
          const latest = await getHarnessSubscriptions();
          if (mountedRef.current) {
            commitSubscriptions(latest, false);
          }
        }

        // Silently sync rankings so ready/unavailable partition reflects new subscription status
        try {
          const latestRankings = await getModelRankings();
          if (mountedRef.current) {
            commitRankings(latestRankings);
          }
        } catch {
          // Keep existing rankings SWR on secondary fetch hiccup
        }
      } catch {
        if (!mountedRef.current) return;
        if (agentType) {
          setHarnessErrorCodes((prev) => ({ ...prev, [agentType]: 'probe_failed' }));
        } else {
          setRefreshErrorCode('probe_failed');
        }
      } finally {
        const cleaned = new Set(probingRef.current);
        cleaned.delete(lockKey);
        probingRef.current = cleaned;
        if (mountedRef.current) {
          setProbingHarnesses(new Set(cleaned));
        }
      }
    },
    [commitRankings, commitSubscriptions],
  );

  const clearQuotaSignals = useCallback(
    async (target: ClearQuotaSignalsRequest = {}) => {
      const lockKey = target.signal_id || target.harness || '__all__';
      if (clearingRef.current.has(lockKey) || clearingRef.current.has('__all__')) {
        return;
      }

      const nextSet = new Set(clearingRef.current);
      nextSet.add(lockKey);
      clearingRef.current = nextSet;
      setClearingSignalKeys(new Set(nextSet));
      setCooldownErrorCode(null);

      try {
        // 严格服务端确认模式（非乐观假清除）：成功后再推进水标并静默同步推荐
        const res = await clearModelRankingQuotaSignals(target);
        if (!mountedRef.current) return;

        const currentRank = rankingsRef.current;
        if (currentRank) {
          const mergedRank: ModelRankingsResponse = {
            ...currentRank,
            server_boot_id: res.server_boot_id ?? currentRank.server_boot_id,
            ranking_rev: res.ranking_rev ?? currentRank.ranking_rev,
            probe_rev: res.probe_rev ?? currentRank.probe_rev,
            main_harness: res.main_harness ?? currentRank.main_harness,
            disabled_harnesses: res.disabled_harnesses ?? currentRank.disabled_harnesses,
            routing_mode: res.routing_mode ?? currentRank.routing_mode,
            routing_reason_code: res.routing_reason_code ?? currentRank.routing_reason_code,
            routing_reason: res.routing_reason ?? currentRank.routing_reason,
            harness_quotas: res.harness_quotas ?? currentRank.harness_quotas,
            quota_signals: res.quota_signals ?? [],
          };
          commitRankings(mergedRank);
        }

        const projectedAfter = projectModelRoutingLamp(res);
        setCooldownClearFeedback({
          clearedCount: typeof res.cleared_count === 'number' ? res.cleared_count : 0,
          stillTightOrFallback: Boolean(
            projectedAfter && projectedAfter.routing_mode !== 'subscription_first',
          ),
          mode: projectedAfter?.routing_mode ?? null,
          at: Date.now(),
        });

        // 静默拉一次最新排名与推荐，确保 Zone B / Zone D 分身推荐即时同步回正
        try {
          const latestRankings = await getModelRankings();
          if (mountedRef.current) {
            commitRankings(latestRankings);
          }
        } catch {
          // 保留上面已确认的高水标合并态
        }
      } catch {
        if (!mountedRef.current) return;
        // 清除失败：原样保留冷却列表（绝不丢失现状），输出结构化错误码
        setCooldownErrorCode('clear_cooldown_failed');
      } finally {
        const cleaned = new Set(clearingRef.current);
        cleaned.delete(lockKey);
        clearingRef.current = cleaned;
        if (mountedRef.current) {
          setClearingSignalKeys(new Set(cleaned));
        }
      }
    },
    [commitRankings],
  );

  const recheckProxy = useCallback(async () => {
    if (recheckingProxyRef.current) return;
    recheckingProxyRef.current = true;
    setRecheckingProxyAdvisory(true);
    setProxyAdvisoryErrorCode(null);

    try {
      const res = await recheckProxyAdvisory();
      if (!mountedRef.current) return;
      const candidate = res.proxy_advisory ?? res;
      commitProxyAdvisory(candidate);
    } catch {
      if (!mountedRef.current) return;
      setProxyAdvisoryErrorCode('proxy_recheck_failed');
    } finally {
      recheckingProxyRef.current = false;
      if (mountedRef.current) {
        setRecheckingProxyAdvisory(false);
      }
    }
  }, [commitProxyAdvisory]);

  const dismissRefreshNotice = useCallback(() => {
    setRefreshErrorCode(null);
    setRefreshCompletedAt(null);
  }, []);

  const dismissCooldownNotice = useCallback(() => {
    setCooldownErrorCode(null);
    setCooldownClearFeedback(null);
  }, []);

  const dismissProxyAdvisoryNotice = useCallback(() => {
    setProxyAdvisoryErrorCode(null);
  }, []);

  // Initial mount load
  useEffect(() => {
    mountedRef.current = true;
    void fetchAllSnapshots(true);
    return () => {
      mountedRef.current = false;
      stopPolling();
    };
  }, [fetchAllSnapshots, stopPolling]);

  // WebSocket real-time push subscription (active only while mounted)
  useEffect(() => {
    const ws = getWebSocketClient();
    const unsubRankings = ws.on(MessageType.DATA_MODEL_RANKING_UPDATED, () => {
      stopPolling();
      void (async () => {
        await fetchAllSnapshots(false);
        if (!mountedRef.current) return;
        if (refreshingRef.current) {
          refreshingRef.current = false;
          setRefreshing(false);
          setRefreshErrorCode(null);
          setRefreshCompletedAt(Date.now());
        }
      })();
    });
    const unsubSubs = ws.on(MessageType.DATA_HARNESS_SUBSCRIPTIONS_UPDATED, () => {
      void (async () => {
        try {
          const [subSnap, rankSnap] = await Promise.all([
            getHarnessSubscriptions(),
            getModelRankings(),
          ]);
          if (!mountedRef.current) return;
          commitSubscriptions(subSnap, false);
          commitRankings(rankSnap);
        } catch {
          // Ignore transient WS refetch error; keep current SWR snapshot
        }
      })();
    });

    const unsubProxy = ws.on(MessageType.DATA_PROXY_ADVISORY_UPDATED, (msg) => {
      const payload = (msg.data ?? msg) as Record<string, unknown>;
      const candidate = payload.proxy_advisory ?? payload;
      if (!commitProxyAdvisory(candidate)) {
        void fetchAllSnapshots(false);
      }
    });

    return () => {
      unsubRankings();
      unsubSubs();
      unsubProxy();
    };
  }, [commitProxyAdvisory, commitRankings, commitSubscriptions, fetchAllSnapshots, stopPolling]);

  const routingLamp = useMemo(() => projectModelRoutingLamp(rankings), [rankings]);
  const proxyAdvisory = useMemo(
    () => projectProxyPathAdvisory(proxyAdvisoryRaw),
    [proxyAdvisoryRaw],
  );
  const proxyAdvisoryShowBadge = useMemo(
    () => shouldShowSettingsProxyBadge(proxyAdvisory),
    [proxyAdvisory],
  );

  const disabledHarnesses = useMemo(() => {
    if (routingLamp?.disabled_harnesses && routingLamp.disabled_harnesses.length > 0) {
      return routingLamp.disabled_harnesses;
    }
    if (Array.isArray(rankings?.disabled_harnesses)) {
      return rankings.disabled_harnesses;
    }
    return [];
  }, [rankings?.disabled_harnesses, routingLamp?.disabled_harnesses]);

  const { externalHarnesses, builtinHarness, subscribedSet, subscribedCount, degradedHarnesses } =
    useMemo(() => {
      const list = (subscriptions?.harnesses ?? []).filter(
        (h) => !isHarnessDisabled(h.agent_type, disabledHarnesses),
      );
      const builtin =
        list.find(
          (h) => h.agent_type === 'coreagent' || h.subscription_capability === 'unsupported',
        ) ?? null;
      const external = list.filter((h) => h !== builtin);
      const subSet = new Set<string>();
      for (const h of external) {
        if (isHarnessOfficiallySubscribed(h)) {
          subSet.add(h.agent_type);
        }
      }
      // If subscriptions snapshot hasn't loaded yet, fall back to rankings.summary.subscribed_harnesses
      if (list.length === 0 && rankings?.summary?.subscribed_harnesses) {
        for (const agent of rankings.summary.subscribed_harnesses) {
          if (!isHarnessDisabled(agent, disabledHarnesses)) {
            subSet.add(agent);
          }
        }
      }
      const degraded = external.filter((h) => isHarnessProbeDegraded(h));
      return {
        externalHarnesses: external,
        builtinHarness: builtin,
        subscribedSet: subSet,
        subscribedCount: subSet.size,
        degradedHarnesses: degraded,
      };
    }, [disabledHarnesses, rankings?.summary?.subscribed_harnesses, subscriptions?.harnesses]);

  const partitioned = useMemo(() => {
    const rawItems = rankings?.items ?? [];
    const rawUnavailable = rankings?.unavailable_items ?? [];
    const hasSubAuthority =
      (subscriptions?.harnesses?.length ?? 0) > 0 ||
      Array.isArray(rankings?.summary?.subscribed_harnesses);
    return partitionModelRankingItems(
      rawItems,
      rawUnavailable,
      hasSubAuthority ? subscribedSet : null,
    );
  }, [
    rankings?.items,
    rankings?.summary?.subscribed_harnesses,
    rankings?.unavailable_items,
    subscribedSet,
    subscriptions?.harnesses?.length,
  ]);

  const endpointProfileCount = useMemo(() => {
    if (connections?.connections) {
      return connections.connections.filter(
        (p) => p.kind === 'endpoint' && Boolean(p.api_key_masked),
      ).length;
    }
    return rankings?.summary?.profile_count ?? 0;
  }, [connections?.connections, rankings?.summary?.profile_count]);

  const isAllUnsubscribed = useMemo(() => {
    return externalHarnesses.length > 0 && subscribedCount === 0;
  }, [externalHarnesses.length, subscribedCount]);

  const isZeroConfig = useMemo(() => {
    if (loading || initialLoadErrorCode) return false;
    const noReady = partitioned.readyItems.length === 0;
    const noSubs = subscribedCount === 0;
    const noProfiles = endpointProfileCount === 0;
    return noReady && noSubs && noProfiles;
  }, [
    endpointProfileCount,
    initialLoadErrorCode,
    loading,
    partitioned.readyItems.length,
    subscribedCount,
  ]);

  return {
    loading,
    refreshing,
    probingHarnesses,
    clearingSignalKeys,
    recheckingProxyAdvisory,
    initialLoadErrorCode,
    refreshErrorCode,
    cooldownErrorCode,
    cooldownClearFeedback,
    proxyAdvisoryErrorCode,
    harnessErrorCodes,
    refreshCompletedAt,
    refreshStatus,
    subscriptions,
    rankings,
    routingLamp,
    proxyAdvisory,
    proxyAdvisoryShowBadge,
    disabledHarnesses,
    connections,
    readyItems: partitioned.readyItems,
    unavailableItems: partitioned.unavailableItems,
    activeModelCount: partitioned.readyItems.length,
    externalHarnesses,
    builtinHarness,
    subscribedCount,
    degradedHarnesses,
    isZeroConfig,
    isAllUnsubscribed,
    reloadAll,
    triggerFullRefresh,
    retryHarnessProbe,
    clearQuotaSignals,
    recheckProxy,
    dismissRefreshNotice,
    dismissCooldownNotice,
    dismissProxyAdvisoryNotice,
  };
}
