/**
 * ModelRoutingLampBar — Settings ▸ Models & Efficiency Runtime Routing Status Lamp.
 *
 * 严格遵循 PM-RELEASE-20261221-MODEL-ROUTING-DECLAUDE 与 04c 视觉定稿规格：
 * - 100% 采信后端权威下发的 routing_mode 与 routing_reason_code，前端绝不私自重算；
 * - 整卡 Double-Bezel 细描边 + 轻顶栏底色（严禁左单边竖线、严禁大红大绿告警条）；
 * - 整屏仅 1 枚实心品牌绿主按钮留在顶栏「立即重新探测与评测」，本组件内全部按钮统一中性次按钮；
 * - 生产代码严禁渲染原型评审用的「三态预览」分段器；
 * - 清除冷却严格走服务端确认模式（支持单条与一键清除全部），清除后若底层余量仍低于警戒线给出克制回执；
 * - 旧版后端未下发 routing_mode（routingLamp === null）时静默返回 null，零报错零闪烁。
 */

import { useMemo, useState } from 'react';
import { useTranslation } from 'react-i18next';
import {
  AlertTriangle,
  ArrowRight,
  CheckCircle2,
  ChevronDown,
  ChevronUp,
  Info,
  RefreshCw,
  X,
} from 'lucide-react';
import type {
  ClearQuotaSignalsRequest,
  ModelRankingItem,
  ModelRankingRecommendations,
  ProxyPathAdvisorySnapshot,
} from '@/types/api';
import {
  isQuotaPctExhausted,
  QUOTA_SHORT_WINDOW_TIGHT_THRESHOLD,
  QUOTA_WEEKLY_TIGHT_THRESHOLD,
  sanitizeEndpointHost,
  type HarnessQuotaProjection,
  type ModelRoutingLampProjectionState,
  type RuntimeQuotaSignalProjection,
} from '@/ontology/readonlyProjection';
import {
  formatShortTimestamp,
  isOfficialSourceKind,
  sortRankingItems,
} from './modelEfficiencyHelpers';
import type { CooldownClearFeedback, ModelEfficiencyErrorCode } from './useModelEfficiency';

interface ModelRoutingLampBarProps {
  routingLamp: ModelRoutingLampProjectionState | null;
  proxyAdvisory?: ProxyPathAdvisorySnapshot | null;
  recheckingProxyAdvisory?: boolean;
  proxyAdvisoryErrorCode?: ModelEfficiencyErrorCode | null;
  onRecheckProxy?: () => void;
  onDismissProxyAdvisoryNotice?: () => void;
  recommendations: ModelRankingRecommendations | null | undefined;
  readyItems: readonly ModelRankingItem[];
  neverProbed: boolean;
  isZeroConfig: boolean;
  clearingSignalKeys: ReadonlySet<string>;
  cooldownErrorCode: ModelEfficiencyErrorCode | null;
  cooldownClearFeedback: CooldownClearFeedback | null;
  onClearSignals: (target?: ClearQuotaSignalsRequest) => void;
  onDismissCooldownNotice: () => void;
  onJumpToProfiles: () => void;
}

function findItemByKey(
  key: string | null | undefined,
  readyItems: readonly ModelRankingItem[],
): ModelRankingItem | null {
  if (!key) return null;
  return readyItems.find((item) => item.candidate_key === key) ?? null;
}

function formatRemainingDuration(
  seconds: number | null | undefined,
  t: (key: string, opts?: Record<string, unknown>) => string,
): string | null {
  if (typeof seconds !== 'number' || !Number.isFinite(seconds) || seconds <= 0) {
    return null;
  }
  const mins = Math.max(1, Math.ceil(seconds / 60));
  if (mins < 60) {
    return t('settings.models.routing.cooldowns.remainingMins', { count: mins });
  }
  const hours = Math.floor(mins / 60);
  const remMins = mins % 60;
  if (remMins === 0) {
    return t('settings.models.routing.cooldowns.remainingHours', { hours });
  }
  return t('settings.models.routing.cooldowns.remainingHoursMins', { hours, mins: remMins });
}

function resolveQuotaBarClass(pct: number | null, tightThreshold: number): string {
  if (pct === null) return '';
  if (isQuotaPctExhausted(pct)) return 'is-low';
  if (pct < tightThreshold) return 'is-warn';
  return '';
}

export default function ModelRoutingLampBar({
  routingLamp,
  proxyAdvisory = null,
  recheckingProxyAdvisory = false,
  proxyAdvisoryErrorCode = null,
  onRecheckProxy,
  onDismissProxyAdvisoryNotice,
  recommendations,
  readyItems,
  neverProbed,
  isZeroConfig,
  clearingSignalKeys,
  cooldownErrorCode,
  cooldownClearFeedback,
  onClearSignals,
  onDismissCooldownNotice,
  onJumpToProfiles,
}: ModelRoutingLampBarProps) {
  const { t } = useTranslation();
  const [detailOpen, setDetailOpen] = useState(false);
  const [proxyStepsOpen, setProxyStepsOpen] = useState(true);

  const primaryQuota: HarnessQuotaProjection | null = useMemo(() => {
    if (!routingLamp || routingLamp.harness_quotas.length === 0) return null;
    if (routingLamp.main_harness) {
      const matched = routingLamp.harness_quotas.find(
        (h) => h.agent_type === routingLamp.main_harness,
      );
      if (matched) return matched;
    }
    return (
      routingLamp.harness_quotas.find((h) => h.subscription_status === 'subscribed') ??
      routingLamp.harness_quotas[0] ??
      null
    );
  }, [routingLamp]);

  const laneTargets = useMemo(() => {
    if (!routingLamp) {
      return {
        primaryLane: null as ModelRankingItem | null,
        secondaryLane: null as ModelRankingItem | null,
        visionFallback: null as ModelRankingItem | null,
      };
    }

    const officialReady = readyItems.filter((it) => isOfficialSourceKind(it.source_kind));
    const apiReady = readyItems.filter((it) => !isOfficialSourceKind(it.source_kind));

    const strongest =
      findItemByKey(recommendations?.strongest_reasoning, readyItems) ??
      sortRankingItems(
        routingLamp.routing_mode === 'api_fallback' ? apiReady : officialReady.length > 0 ? officialReady : readyItems,
        'capability',
      )[0] ??
      null;

    const concrete =
      findItemByKey(recommendations?.concrete_execution, readyItems) ??
      findItemByKey(recommendations?.best_efficiency, readyItems) ??
      sortRankingItems(readyItems, 'efficiency')[0] ??
      null;

    const overflowApi =
      findItemByKey(recommendations?.hybrid_overflow_api, readyItems) ??
      sortRankingItems(apiReady, 'efficiency')[0] ??
      concrete;

    const visionPool =
      routingLamp.routing_mode === 'api_fallback'
        ? apiReady.filter((it) => it.supports_vision === true)
        : readyItems.filter((it) => it.supports_vision === true);
    const visionFallback =
      sortRankingItems(visionPool, 'capability')[0] ??
      (strongest?.supports_vision ? strongest : null);

    if (routingLamp.routing_mode === 'api_fallback') {
      return {
        primaryLane: overflowApi ?? strongest,
        secondaryLane: visionFallback,
        visionFallback,
      };
    }
    if (routingLamp.routing_mode === 'hybrid_overflow') {
      return {
        primaryLane: strongest,
        secondaryLane: overflowApi,
        visionFallback,
      };
    }
    return {
      primaryLane: strongest,
      secondaryLane: concrete,
      visionFallback,
    };
  }, [readyItems, recommendations, routingLamp]);

  // 旧版后端同时缺省 routing_mode 与 proxy_advisory：静默降级不渲染，零报错
  if (!routingLamp && !proxyAdvisory) {
    return null;
  }

  const renderProxyAdvisoryBlock = () => {
    if (!proxyAdvisory) return null;
    const isUrgent =
      proxyAdvisory.severity === 'urgent' || proxyAdvisory.severity === 'expired';
    const isExpired = proxyAdvisory.severity === 'expired' || proxyAdvisory.status === 'expired';
    const isDegraded = proxyAdvisory.status === 'check_degraded';
    const days = proxyAdvisory.days_remaining;
    const cutoff = proxyAdvisory.cutoff_date || '—';

    const title = isExpired
      ? t('settings.models.proxyAdvisory.titleExpired')
      : isDegraded
        ? t('settings.models.proxyAdvisory.titleDegraded')
        : isUrgent
          ? t('settings.models.proxyAdvisory.titleUrgent')
          : t('settings.models.proxyAdvisory.titleAdvisory');

    const pill = isExpired
      ? t('settings.models.proxyAdvisory.badgeOverdue')
      : isDegraded
        ? t('settings.models.proxyAdvisory.badgeDegraded')
        : isUrgent && days !== null
          ? t('settings.models.proxyAdvisory.badgeLastWeek', { days })
          : days !== null
            ? t('settings.models.proxyAdvisory.badgeDaysLeft', { days })
            : t('settings.models.proxyAdvisory.badgeDegraded');

    const reasonKey = `settings.models.proxyAdvisory.reason.${proxyAdvisory.reason_code.replace(/^proxy\./, '')}`;
    const reason = t(reasonKey, {
      date: cutoff,
      days: days ?? '—',
      defaultValue: t('settings.models.proxyAdvisory.reason.pathChangeUpcoming', {
        date: cutoff,
        days: days ?? '—',
      }),
    });

    return (
      <div
        className={`mrank-proxy-adv ${isUrgent ? 'is-urgent' : 'is-advisory'}`}
        data-testid="mrank-proxy-advisory"
        data-severity={proxyAdvisory.severity}
        data-status={proxyAdvisory.status}
      >
        <div className="mrank-proxy-adv-hd">
          <div className="mrank-proxy-adv-hd-l">
            <AlertTriangle size={14} className="mrank-proxy-adv-ic" aria-hidden="true" />
            <span className="mrank-proxy-adv-title">{title}</span>
            <span className="mrank-proxy-adv-pill" data-testid="mrank-proxy-advisory-pill">
              {pill}
            </span>
          </div>
          <button
            type="button"
            className="mrank-cool-btn"
            data-testid="mrank-proxy-steps-toggle"
            aria-expanded={proxyStepsOpen}
            onClick={() => setProxyStepsOpen((v) => !v)}
          >
            <span>
              {proxyStepsOpen
                ? t('settings.models.proxyAdvisory.stepsToggleHide')
                : t('settings.models.proxyAdvisory.stepsToggleShow')}
            </span>
            {proxyStepsOpen ? <ChevronUp size={12} /> : <ChevronDown size={12} />}
          </button>
        </div>

        <p className="mrank-proxy-adv-desc">{reason}</p>

        <div className="mrank-proxy-adv-facts">
          <div className="mrank-proxy-adv-fact">
            <span className="mrank-proxy-adv-fk">
              {t('settings.models.proxyAdvisory.cutoffLabel')}
            </span>
            <span className="mrank-proxy-adv-fv is-accent" data-testid="mrank-proxy-cutoff">
              {cutoff}
              {days !== null && !isExpired
                ? ` (${t('settings.models.proxyAdvisory.badgeDaysLeft', { days })})`
                : ''}
            </span>
          </div>
          <div className="mrank-proxy-adv-fact">
            <span className="mrank-proxy-adv-fk">
              {t('settings.models.proxyAdvisory.orderFactLabel')}
            </span>
            <span className="mrank-proxy-adv-fv">
              {t('settings.models.proxyAdvisory.orderFactValue')}
            </span>
          </div>
        </div>

        {proxyAdvisory.affected_connections.length > 0 && (
          <div className="mrank-proxy-adv-conns" data-testid="mrank-proxy-affected-list">
            {proxyAdvisory.affected_connections.map((conn) => {
              const safeHost = sanitizeEndpointHost(conn.host_masked);
              return (
                <div
                  key={conn.profile_id}
                  className="mrank-proxy-conn-chip"
                  data-testid={`mrank-proxy-conn-${conn.profile_id}`}
                >
                  <span className="mrank-proxy-conn-name">{conn.profile_name}</span>
                  {safeHost ? <code className="mrank-proxy-conn-host">{safeHost}</code> : null}
                  <span className={`mrank-proxy-conn-st is-${conn.check_status}`}>
                    {t(`settings.models.proxyAdvisory.checkStatus.${conn.check_status}`)}
                  </span>
                </div>
              );
            })}
          </div>
        )}

        {proxyStepsOpen && proxyAdvisory.migration_step_codes.length > 0 && (
          <ol className="mrank-proxy-steps" data-testid="mrank-proxy-steps">
            {proxyAdvisory.migration_step_codes.map((code, idx) => (
              <li key={code} className="mrank-proxy-step">
                <span className="mrank-proxy-step-num">{idx + 1}</span>
                <div className="mrank-proxy-step-body">
                  <b>{t(`settings.models.proxyAdvisory.steps.${code}.title`)}</b>
                  <span>{t(`settings.models.proxyAdvisory.steps.${code}.desc`)}</span>
                </div>
              </li>
            ))}
          </ol>
        )}

        {proxyAdvisoryErrorCode && (
          <div
            className="salert err mrank-lamp-inline-alert"
            role="alert"
            data-testid="mrank-proxy-recheck-error"
          >
            <AlertTriangle size={14} className="mrank-alert-ico" />
            <div className="mrank-alert-body">
              <span>{t('settings.models.proxyAdvisory.recheckFailed')}</span>
            </div>
            {onDismissProxyAdvisoryNotice && (
              <button
                type="button"
                className="mrank-alert-close"
                aria-label={t('settings.models.dismiss')}
                onClick={onDismissProxyAdvisoryNotice}
              >
                <X size={13} />
              </button>
            )}
          </div>
        )}

        <div className="mrank-proxy-adv-ft">
          <span className="mrank-proxy-adv-note">
            {t('settings.models.proxyAdvisory.directUnaffected')}
          </span>
          <div className="mrank-proxy-adv-actions">
            {onRecheckProxy && (
              <button
                type="button"
                className="mrank-cool-btn"
                data-testid="mrank-proxy-recheck-btn"
                disabled={recheckingProxyAdvisory}
                onClick={onRecheckProxy}
              >
                <RefreshCw
                  size={11}
                  className={recheckingProxyAdvisory ? 'mrank-spin' : undefined}
                />
                <span>
                  {recheckingProxyAdvisory
                    ? t('settings.models.proxyAdvisory.recheckingBtn')
                    : t('settings.models.proxyAdvisory.recheckBtn')}
                </span>
              </button>
            )}
            <button
              type="button"
              className="mrank-cool-btn"
              data-testid="mrank-proxy-go-profiles-btn"
              onClick={onJumpToProfiles}
            >
              <span>{t('settings.models.proxyAdvisory.goConnectionsBtn')}</span>
              <ArrowRight size={11} />
            </button>
          </div>
        </div>
      </div>
    );
  };

  if (!routingLamp) {
    return (
      <section className="mrank-lamp is-proxy-only" data-testid="mrank-routing-lamp">
        <div className="mrank-lamp-bd">{renderProxyAdvisoryBlock()}</div>
      </section>
    );
  }

  const isNeverProbedState =
    routingLamp.routing_reason_code === 'routing.neverProbed' ||
    (neverProbed && routingLamp.quota_signals.length === 0 && !isZeroConfig);
  const isNeutralGuide = isZeroConfig || isNeverProbedState;
  const mode = routingLamp.routing_mode;
  const isHybrid = !isNeutralGuide && mode === 'hybrid_overflow';
  const isFallback = !isNeutralGuide && mode === 'api_fallback';
  const isAbundant = !isNeutralGuide && mode === 'subscription_first';

  const lampCls = isHybrid ? 'is-hybrid' : isFallback ? 'is-fallback' : '';
  const ledCls = isNeutralGuide
    ? 'is-neutral'
    : isHybrid
      ? 'is-hybrid'
      : isFallback
        ? 'is-fallback'
        : 'is-abundant';

  const titleText = isZeroConfig
    ? t('settings.models.routing.meta.zeroConfigTitle')
    : isNeverProbedState
      ? t('settings.models.routing.meta.neverProbedTitle')
      : t(`settings.models.routing.modes.${mode}.title`);

  const pillText = isZeroConfig
    ? t('settings.models.routing.meta.zeroConfigBadge')
    : isNeverProbedState
      ? t('settings.models.routing.meta.neverProbedBadge')
      : t(`settings.models.routing.modes.${mode}.badge`);

  const reasonText = (() => {
    if (routingLamp.routing_reason_code) {
      const codeKey = `settings.models.routing.reasons.${routingLamp.routing_reason_code.replace(/^routing\./, '')}`;
      const translated = t(codeKey, {
        harness: primaryQuota?.display_name || routingLamp.main_harness || '—',
        pct: primaryQuota?.effective_remaining_pct ?? '—',
        count: routingLamp.quota_signals.length,
        defaultValue: '',
      });
      if (translated) return translated;
    }
    return routingLamp.routing_reason || t(`settings.models.routing.modes.${mode}.desc`);
  })();

  const signals = routingLamp.quota_signals;
  const isClearingAll = clearingSignalKeys.has('__all__');
  const primaryDisplayName =
    primaryQuota?.display_name || routingLamp.main_harness || t('settings.models.routing.meta.unknownHarness');

  const isAgyPrimary = (primaryQuota?.agent_type || routingLamp.main_harness) === 'agy';
  const weeklyPct = primaryQuota?.weekly_remaining_pct ?? null;
  const shortPct = primaryQuota?.short_window_remaining_pct ?? null;
  const displayShortPct = isAgyPrimary ? null : shortPct;
  const effectivePct = primaryQuota?.effective_remaining_pct ?? null;
  const resetText = primaryQuota?.reset_at ? formatShortTimestamp(primaryQuota.reset_at) : null;
  const quotaRuleKey = `settings.models.routing.meta.${isAgyPrimary ? 'agyQuotaRule' : 'quotaRule'}${
    isFallback ? 'Fallback' : isHybrid ? 'Hybrid' : 'Abundant'
  }${(isFallback || isHybrid) && resetText ? 'Reset' : ''}`;

  const renderSourcePill = (item: ModelRankingItem) => {
    const isOfficial = isOfficialSourceKind(item.source_kind);
    if (isOfficial) {
      return (
        <span className="mrank-src-pill is-official">
          {isHybrid
            ? t('settings.models.routing.lanes.keepOfficialBadge')
            : t('settings.models.binding.official')}
        </span>
      );
    }
    return (
      <span className="mrank-src-pill is-api">
        {item.profile_name || item.source_label || t('settings.models.binding.profileApi')}
      </span>
    );
  };

  const renderSignalRow = (sig: RuntimeQuotaSignalProjection) => {
    const rowClearing = isClearingAll || clearingSignalKeys.has(sig.signal_id);
    const kindLabel =
      sig.kind === 'quota_exhausted'
        ? t('settings.models.routing.cooldowns.kindExhausted')
        : t('settings.models.routing.cooldowns.kindRateLimited');
    const remDuration = formatRemainingDuration(sig.remaining_seconds, t);
    const untilText = sig.cooldown_until ? formatShortTimestamp(sig.cooldown_until) : null;

    return (
      <div
        key={sig.signal_id}
        className="mrank-cool-item"
        data-testid={`mrank-cool-item-${sig.signal_id}`}
      >
        <div className="mrank-cool-item-l">
          <span
            className={`mrank-cap-badge ${sig.kind === 'quota_exhausted' ? 'is-route-split' : ''}`}
          >
            {kindLabel}
          </span>
          <code>
            {sig.display_name}
            {sig.model_group ? ` · ${sig.model_group}` : ''}
          </code>
          {sig.summary && <span className="mrank-cool-summary">{sig.summary}</span>}
          {sig.hit_count > 1 && (
            <span className="mrank-cool-meta">
              {t('settings.models.routing.cooldowns.hitCount', { count: sig.hit_count })}
            </span>
          )}
        </div>
        <div className="mrank-cool-item-r">
          <span className="mrank-cool-meta">
            {untilText
              ? t('settings.models.routing.cooldowns.expiresAt', { time: untilText })
              : remDuration || ''}
          </span>
          <button
            type="button"
            className="mrank-cool-btn"
            disabled={rowClearing}
            data-testid={`mrank-cool-clear-one-${sig.signal_id}`}
            onClick={() => onClearSignals({ signal_id: sig.signal_id })}
          >
            {rowClearing ? (
              <>
                <RefreshCw size={11} className="mrank-spin" />
                <span>{t('settings.models.routing.cooldowns.clearing')}</span>
              </>
            ) : (
              <span>{t('settings.models.routing.cooldowns.clearOne')}</span>
            )}
          </button>
        </div>
      </div>
    );
  };

  return (
    <section
      className={`mrank-lamp ${lampCls}`}
      data-testid="mrank-routing-lamp"
      data-routing-mode={isNeutralGuide ? 'neutral' : mode}
    >
      <div className="mrank-lamp-hd">
        <div className="mrank-lamp-hd-l">
          <span className={`mrank-lamp-led ${ledCls}`} aria-hidden="true" />
          <span className="mrank-lamp-title" data-testid="mrank-lamp-title">
            {titleText}
          </span>
          <span className={`mrank-lamp-pill ${ledCls}`} data-testid="mrank-lamp-pill">
            {pillText}
          </span>
        </div>
        {isZeroConfig && (
          <div className="mrank-lamp-hd-r">
            <button
              type="button"
              className="dt-set-link"
              data-testid="mrank-lamp-zero-config-jump"
              onClick={onJumpToProfiles}
            >
              <span>{t('settings.models.routing.meta.goConfigureProviders')}</span>
              <ArrowRight size={12} />
            </button>
          </div>
        )}
      </div>

      <div className="mrank-lamp-bd">
        {renderProxyAdvisoryBlock()}
        {isNeutralGuide ? (
          <div className="mrank-lamp-reason" data-testid="mrank-lamp-trigger-reason">
            <div className="mrank-lamp-reason-l">
              <Info size={14} />
              <span>
                {isZeroConfig
                  ? t('settings.models.routing.meta.zeroConfigHint')
                  : t('settings.models.routing.meta.neverProbedHint')}
              </span>
            </div>
          </div>
        ) : (
          <>
            {(isHybrid || isFallback) && (
              <div
                className={`mrank-lamp-reason ${isHybrid ? 'is-warn' : 'is-info'}`}
                data-testid="mrank-lamp-trigger-reason"
              >
                <div className="mrank-lamp-reason-l">
                  {isHybrid ? <AlertTriangle size={14} /> : <Info size={14} />}
                  <div>
                    <b>{t('settings.models.routing.meta.triggerReasonLabel')}</b>
                    <span>{reasonText}</span>
                  </div>
                </div>
              </div>
            )}

            <div className="mrank-lamp-grid">
              {/* 左格：默认主底座与双窗有效余量 */}
              <div className="mrank-lamp-box" data-testid="mrank-lamp-quota-box">
                <div className="mrank-lamp-box-hd">
                  <span>{t('settings.models.routing.meta.defaultHarnessQuota')}</span>
                  <span className="mono">
                    {primaryDisplayName}
                    {effectivePct !== null
                      ? ` · ${t('settings.models.routing.meta.effectivePct', { pct: effectivePct })}`
                      : ''}
                  </span>
                </div>

                {weeklyPct !== null || displayShortPct !== null ? (
                  <div className="mrank-qlist">
                    {weeklyPct !== null && (
                      <div className="mrank-qrow" data-testid="mrank-lamp-weekly-row">
                        <span>
                          {isAgyPrimary
                            ? t('settings.models.routing.meta.agyWeeklyWindow')
                            : t('settings.models.routing.meta.weeklyWindow')}
                        </span>
                        <span className="mrank-qbar">
                          <i
                            className={resolveQuotaBarClass(weeklyPct, QUOTA_WEEKLY_TIGHT_THRESHOLD)}
                            style={{ width: `${Math.max(weeklyPct, 2)}%` }}
                          />
                        </span>
                        <span
                          className={`qval ${resolveQuotaBarClass(weeklyPct, QUOTA_WEEKLY_TIGHT_THRESHOLD)}`}
                        >
                          {weeklyPct}%
                        </span>
                      </div>
                    )}
                    {displayShortPct !== null && (
                      <div className="mrank-qrow" data-testid="mrank-lamp-short-row">
                        <span>{t('settings.models.routing.meta.shortWindow')}</span>
                        <span className="mrank-qbar">
                          <i
                            className={resolveQuotaBarClass(
                              displayShortPct,
                              QUOTA_SHORT_WINDOW_TIGHT_THRESHOLD,
                            )}
                            style={{ width: `${Math.max(displayShortPct, 2)}%` }}
                          />
                        </span>
                        <span
                          className={`qval ${resolveQuotaBarClass(
                            displayShortPct,
                            QUOTA_SHORT_WINDOW_TIGHT_THRESHOLD,
                          )}`}
                        >
                          {displayShortPct}%
                        </span>
                      </div>
                    )}
                  </div>
                ) : (
                  <div className="mrank-lamp-note" data-testid="mrank-lamp-no-pct-note">
                    {t('settings.models.routing.meta.noPctQuotaSummary', {
                      harness: primaryDisplayName,
                    })}
                  </div>
                )}

                <div className="mrank-lamp-note" data-testid="mrank-lamp-quota-rule">
                  {t(quotaRuleKey, resetText ? { time: resetText } : undefined)}
                </div>
              </div>

              {/* 右格：当前全员生效用模策略 */}
              <div className="mrank-lamp-box" data-testid="mrank-lamp-policy-box">
                <div className="mrank-lamp-box-hd">
                  <span>{t(`settings.models.routing.lanes.${mode}.heading`)}</span>
                  <span className="mono">{t(`settings.models.routing.lanes.${mode}.tag`)}</span>
                </div>

                <div className="mrank-lane-list">
                  <div className="mrank-lane-row">
                    <span className="mrank-lane-k">
                      {t(`settings.models.routing.lanes.${mode}.primaryLabel`)}
                    </span>
                    <span className="mrank-lane-v">
                      {laneTargets.primaryLane ? (
                        <>
                          <code title={laneTargets.primaryLane.model_id}>
                            {laneTargets.primaryLane.model_id}
                          </code>
                          {renderSourcePill(laneTargets.primaryLane)}
                        </>
                      ) : (
                        <span className="mrank-lamp-note">—</span>
                      )}
                    </span>
                  </div>

                  <div className="mrank-lane-row">
                    <span className="mrank-lane-k">
                      {t(`settings.models.routing.lanes.${mode}.secondaryLabel`)}
                    </span>
                    <span className="mrank-lane-v">
                      {laneTargets.secondaryLane ? (
                        <>
                          <code title={laneTargets.secondaryLane.model_id}>
                            {laneTargets.secondaryLane.model_id}
                          </code>
                          {renderSourcePill(laneTargets.secondaryLane)}
                        </>
                      ) : (
                        <span className="mrank-lamp-note">—</span>
                      )}
                    </span>
                  </div>
                </div>

                <div className="mrank-lamp-note">
                  {t(`settings.models.routing.lanes.${mode}.note`)}
                </div>
              </div>
            </div>
          </>
        )}

        {/* 清除冷却失败提示（保留原冷却列表，绝不丢现状） */}
        {cooldownErrorCode && (
          <div className="salert err mrank-lamp-inline-alert" role="alert" data-testid="mrank-cool-error-notice">
            <AlertTriangle size={14} className="mrank-alert-ico" />
            <div className="mrank-alert-body">
              <span>{t('settings.models.routing.errors.clearFailed')}</span>
            </div>
            <button
              type="button"
              className="mrank-alert-close"
              aria-label={t('settings.models.dismiss')}
              onClick={onDismissCooldownNotice}
            >
              <X size={13} />
            </button>
          </div>
        )}

        {/* 清除冷却成功克制回执（若清除后余量仍低，明确告知需等周期重置） */}
        {!cooldownErrorCode && cooldownClearFeedback && (
          <div className="salert ok mrank-lamp-inline-alert" role="status" data-testid="mrank-cool-cleared-notice">
            <CheckCircle2 size={14} className="mrank-alert-ico" />
            <div className="mrank-alert-body">
              <span>
                {cooldownClearFeedback.stillTightOrFallback
                  ? t('settings.models.routing.cooldowns.clearedStillTightNotice', {
                      count: cooldownClearFeedback.clearedCount,
                    })
                  : t('settings.models.routing.cooldowns.clearedNotice', {
                      count: cooldownClearFeedback.clearedCount,
                    })}
              </span>
            </div>
            <button
              type="button"
              className="mrank-alert-close"
              aria-label={t('settings.models.dismiss')}
              onClick={onDismissCooldownNotice}
            >
              <X size={13} />
            </button>
          </div>
        )}
      </div>

      {/* 底部运行期冷却管理条（仅当存在活跃冷却记录时展示，非活跃不制造冗余按钮） */}
      {!isAbundant && signals.length > 0 && (
        <>
          <div className="mrank-cool-bar" data-testid="mrank-cool-bar">
            <div className="mrank-cool-l">
              <span className="mrank-dot-warn" aria-hidden="true" />
              <span>
                {t('settings.models.routing.cooldowns.barSummary', {
                  count: signals.length,
                  harness: signals[0].display_name,
                  kind:
                    signals[0].kind === 'quota_exhausted'
                      ? t('settings.models.routing.cooldowns.kindExhausted')
                      : t('settings.models.routing.cooldowns.kindRateLimited'),
                })}
              </span>
            </div>
            <div className="mrank-cool-r">
              <button
                type="button"
                className="mrank-cool-btn"
                data-testid="mrank-cool-toggle-btn"
                aria-expanded={detailOpen}
                onClick={() => setDetailOpen((v) => !v)}
              >
                <span>
                  {detailOpen
                    ? t('settings.models.routing.cooldowns.toggleHide')
                    : t('settings.models.routing.cooldowns.toggleShow', { count: signals.length })}
                </span>
                {detailOpen ? <ChevronUp size={12} /> : <ChevronDown size={12} />}
              </button>
              <button
                type="button"
                className="mrank-cool-btn"
                disabled={isClearingAll}
                data-testid="mrank-cool-clear-all-btn"
                onClick={() => onClearSignals({})}
              >
                {isClearingAll ? (
                  <>
                    <RefreshCw size={11} className="mrank-spin" />
                    <span>{t('settings.models.routing.cooldowns.clearing')}</span>
                  </>
                ) : (
                  <span>{t('settings.models.routing.cooldowns.clearAll')}</span>
                )}
              </button>
            </div>
          </div>

          {detailOpen && (
            <div className="mrank-cool-detail" data-testid="mrank-cool-detail">
              {signals.map(renderSignalRow)}
            </div>
          )}
        </>
      )}
    </section>
  );
}
