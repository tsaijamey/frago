/**
 * Zone A — Local Harness Official Subscription Probe & Binding Status.
 * 2×2 symmetric card grid for external CLIs + full-width CoreAgent built-in row.
 */

import { useState } from 'react';
import { useTranslation } from 'react-i18next';
import {
  AlertTriangle,
  ArrowRight,
  ChevronDown,
  ChevronUp,
  Cpu,
  RefreshCw,
  Terminal,
} from 'lucide-react';
import type { HarnessBinding, HarnessSubscriptionItem, RoleBinding } from '@/types/api';
import {
  isHarnessOfficiallySubscribed,
  isHarnessProbeDegraded,
  isQuotaGroupLow,
} from '@/ontology/readonlyProjection';
import { buildExpandedProbeReceipt } from './modelEfficiencyHelpers';
import type { ModelEfficiencyErrorCode } from './useModelEfficiency';

interface HarnessSubscriptionSectionProps {
  externalHarnesses: HarnessSubscriptionItem[];
  builtinHarness: HarnessSubscriptionItem | null;
  mainHarness?: string | null;
  harnessBindings?: HarnessBinding[];
  roleBindings?: RoleBinding[];
  neverProbed?: boolean;
  probingHarnesses: ReadonlySet<string>;
  harnessErrorCodes: Record<string, ModelEfficiencyErrorCode>;
  onRetryHarness: (agentType: string) => void;
  onJumpToHarnesses: () => void;
}

export default function HarnessSubscriptionSection({
  externalHarnesses,
  builtinHarness,
  mainHarness,
  harnessBindings,
  roleBindings,
  neverProbed = false,
  probingHarnesses,
  harnessErrorCodes,
  onRetryHarness,
  onJumpToHarnesses,
}: HarnessSubscriptionSectionProps) {
  const { t } = useTranslation();
  const [expandedSet, setExpandedSet] = useState<Set<string>>(() => new Set());

  const toggleExpand = (agentType: string) => {
    setExpandedSet((prev) => {
      const next = new Set(prev);
      if (next.has(agentType)) next.delete(agentType);
      else next.add(agentType);
      return next;
    });
  };

  const bindingByAgent = new Map<string, HarnessBinding>();
  for (const b of harnessBindings ?? []) {
    bindingByAgent.set(b.agent_type, b);
  }

  const renderStatusPill = (item: HarnessSubscriptionItem, isProbing: boolean) => {
    if (isProbing) {
      return (
        <span className="mrank-hcard-st is-probing" data-testid={`harness-status-${item.agent_type}`}>
          <RefreshCw size={10} className="mrank-spin" />
          <span>{t('settings.models.status.probing')}</span>
        </span>
      );
    }
    if (isHarnessOfficiallySubscribed(item)) {
      return (
        <span className="mrank-hcard-st is-sub" data-testid={`harness-status-${item.agent_type}`}>
          <span className="mrank-dot-ok" aria-hidden="true" />
          <span>{t('settings.models.status.subscribed')}</span>
        </span>
      );
    }
    if (item.subscription_status === 'probe_timeout') {
      return (
        <span className="mrank-hcard-st is-warn" data-testid={`harness-status-${item.agent_type}`}>
          <span className="mrank-dot-warn" aria-hidden="true" />
          <span>{t('settings.models.status.probeTimeout')}</span>
        </span>
      );
    }
    if (item.subscription_status === 'probe_error') {
      return (
        <span className="mrank-hcard-st is-warn" data-testid={`harness-status-${item.agent_type}`}>
          <span className="mrank-dot-warn" aria-hidden="true" />
          <span>{t('settings.models.status.probeError')}</span>
        </span>
      );
    }
    if (item.subscription_status === 'api_key_only') {
      return (
        <span className="mrank-hcard-st is-unsub" data-testid={`harness-status-${item.agent_type}`}>
          <span className="mrank-dot-muted" aria-hidden="true" />
          <span>{t('settings.models.status.apiKeyOnly')}</span>
        </span>
      );
    }
    if (item.subscription_status === 'not_installed') {
      return (
        <span className="mrank-hcard-st is-unsub" data-testid={`harness-status-${item.agent_type}`}>
          <span className="mrank-dot-muted" aria-hidden="true" />
          <span>{t('settings.models.status.notInstalled')}</span>
        </span>
      );
    }
    return (
      <span className="mrank-hcard-st is-unsub" data-testid={`harness-status-${item.agent_type}`}>
        <span className="mrank-dot-muted" aria-hidden="true" />
        <span>{t('settings.models.status.unsubscribed')}</span>
      </span>
    );
  };

  const renderBindingPill = (item: HarnessSubscriptionItem) => {
    if (item.binding_mode === 'official_subscription') {
      return (
        <span className="mrank-src-pill is-official">
          {t('settings.models.binding.official')}
        </span>
      );
    }
    if (item.binding_mode === 'official_unverified_or_missing') {
      return (
        <span className="mrank-src-pill is-warn">
          {t('settings.models.binding.officialUnverified')}
        </span>
      );
    }
    if (item.binding_mode === 'profile_api') {
      return (
        <span className="mrank-src-pill is-api">
          {t('settings.models.binding.profileApi')}
        </span>
      );
    }
    return (
      <span className="mrank-src-pill is-off">
        {t('settings.models.binding.unbound')}
      </span>
    );
  };

  const renderPlainSummary = (item: HarnessSubscriptionItem): string => {
    const hasProbeRecord = Boolean(
      item.probed_at || item.probe_command || item.probe_output_preview,
    );
    if (neverProbed && !hasProbeRecord) {
      if (item.subscription_status === 'not_installed' || !item.installed) {
        return t('settings.models.harnesses.summary.neverProbedNotInstalled');
      }
      return t('settings.models.harnesses.summary.neverProbed');
    }
    if (isHarnessOfficiallySubscribed(item)) {
      const cnt = item.official_models_count ?? 0;
      if (cnt > 0) {
        return t('settings.models.harnesses.summary.subscribedWithCount', { count: cnt });
      }
      return t('settings.models.harnesses.summary.subscribed');
    }
    if (item.subscription_status === 'api_key_only') {
      return t('settings.models.harnesses.summary.apiKeyOnly');
    }
    if (item.subscription_status === 'not_installed') {
      return t('settings.models.harnesses.summary.notInstalled');
    }
    if (item.subscription_status === 'probe_timeout') {
      return t('settings.models.harnesses.summary.probeTimeout');
    }
    if (item.subscription_status === 'probe_error') {
      return t('settings.models.harnesses.summary.probeError');
    }
    if (!hasProbeRecord) {
      return t('settings.models.harnesses.summary.neverProbed');
    }
    return t('settings.models.harnesses.summary.unsubscribed');
  };

  // CoreAgent 无原生官方订阅概念：仅当实际绑定了非 official 的 API Profile 时展示绑定名
  const coreagentRoleBinding = roleBindings?.find((b) => b.role === 'coreagent');
  const coreagentHarnessBinding = bindingByAgent.get('coreagent');
  const rawCoreProfileId =
    (coreagentRoleBinding?.profile_id && coreagentRoleBinding.profile_id !== 'official'
      ? coreagentRoleBinding.profile_id
      : null) ||
    (builtinHarness?.bound_profile_id && builtinHarness.bound_profile_id !== 'official'
      ? builtinHarness.bound_profile_id
      : null) ||
    (coreagentHarnessBinding?.main_profile_id &&
    coreagentHarnessBinding.main_profile_id !== 'official'
      ? coreagentHarnessBinding.main_profile_id
      : null);
  const rawCoreProfileName =
    coreagentRoleBinding?.connection?.name ||
    (rawCoreProfileId &&
    builtinHarness?.bound_profile_name &&
    builtinHarness.bound_profile_name.toLowerCase() !== 'official subscription'
      ? builtinHarness.bound_profile_name
      : null) ||
    (rawCoreProfileId ? builtinHarness?.bound_model || rawCoreProfileId : null);
  const hasCoreApiProfile = Boolean(rawCoreProfileId && rawCoreProfileName);

  return (
    <section className="mrank-card" data-testid="mrank-zone-harnesses">
      <div className="mrank-card-hd">
        <div>
          <h3>
            <Terminal size={14} strokeWidth={1.7} />
            <span>{t('settings.models.harnesses.title')}</span>
          </h3>
          <p className="mrank-card-sub">{t('settings.models.harnesses.subtitle')}</p>
        </div>
        <button
          type="button"
          className="dt-set-link"
          data-testid="mrank-jump-harnesses"
          onClick={onJumpToHarnesses}
        >
          <span>{t('settings.models.harnesses.adjustLink')}</span>
          <ArrowRight size={12} />
        </button>
      </div>

      <div className="mrank-card-bd">
        {externalHarnesses.length > 0 ? (
          <div className="mrank-hgrid">
            {externalHarnesses.map((item) => {
              const isOpen = expandedSet.has(item.agent_type);
              const isProbing =
                probingHarnesses.has(item.agent_type) || probingHarnesses.has('__all__');
              const hasLocalRetryErr = Boolean(harnessErrorCodes[item.agent_type]);
              const isDegraded =
                (!neverProbed && isHarnessProbeDegraded(item)) || hasLocalRetryErr;
              const binding = bindingByAgent.get(item.agent_type);
              const protocolLabel = item.protocol_label || binding?.protocol_label || item.protocol || '';
              const modelOrProfileText =
                item.bound_model ||
                item.bound_profile_name ||
                binding?.main_native_model ||
                binding?.detected_native_model ||
                '—';
              const plainSummary = renderPlainSummary(item);
              const hasRealProbeReceipt = Boolean(
                item.probe_command || item.probe_output_preview || item.probed_at,
              );
              const showRetryBtn =
                item.subscription_status === 'probe_timeout' ||
                item.subscription_status === 'probe_error' ||
                hasLocalRetryErr;

              return (
                <div
                  key={item.agent_type}
                  role="button"
                  tabIndex={0}
                  aria-expanded={isOpen}
                  data-testid={`harness-card-${item.agent_type}`}
                  className={`mrank-hcard${isOpen ? ' is-open' : ''}${isDegraded ? ' is-warn' : ''}`}
                  onClick={() => toggleExpand(item.agent_type)}
                  onKeyDown={(e) => {
                    if (e.key === 'Enter' || e.key === ' ') {
                      e.preventDefault();
                      toggleExpand(item.agent_type);
                    }
                  }}
                >
                  <div className="mrank-hcard-top">
                    <span className="mrank-hcard-nm">{item.display_name}</span>
                    {mainHarness && item.agent_type === mainHarness && (
                      <span
                        className="mrank-cap-badge is-route-keep"
                        data-testid={`harness-main-badge-${item.agent_type}`}
                      >
                        {t('settings.models.harnesses.mainHarnessBadge')}
                      </span>
                    )}
                    {protocolLabel && <span className="s-kind">{protocolLabel}</span>}
                    {renderStatusPill(item, isProbing)}
                  </div>

                  <div className="mrank-hcard-bind">
                    <div className="mrank-hcard-bind-l">
                      {renderBindingPill(item)}
                      <span className="mrank-hcard-model" title={modelOrProfileText}>
                        {modelOrProfileText}
                      </span>
                    </div>
                    <div className="mrank-hcard-actions">
                      {showRetryBtn && (
                        <button
                          type="button"
                          className="mrank-inline-retry"
                          disabled={isProbing}
                          data-testid={`harness-retry-${item.agent_type}`}
                          onClick={(e) => {
                            e.stopPropagation();
                            onRetryHarness(item.agent_type);
                          }}
                        >
                          <RefreshCw size={11} className={isProbing ? 'mrank-spin' : ''} />
                          <span>{t('settings.models.harnesses.retryRow')}</span>
                        </button>
                      )}
                      <span className="mrank-receipt-toggle">
                        <span>
                          {isOpen
                            ? t('settings.models.harnesses.collapseReceipt')
                            : t('settings.models.harnesses.expandReceipt')}
                        </span>
                        {isOpen ? <ChevronUp size={12} /> : <ChevronDown size={12} />}
                      </span>
                    </div>
                  </div>

                  {item.quota_groups && item.quota_groups.length > 0 && (
                    <div className="mrank-quota-row">
                      {item.quota_groups.map((q) => {
                        const weeklyPct = q.weekly_remaining_pct;
                        const shortPct = q.short_window_remaining_pct;
                        const hasWeekly = typeof weeklyPct === 'number' && Number.isFinite(weeklyPct);
                        const hasShort = typeof shortPct === 'number' && Number.isFinite(shortPct);
                        const low = isQuotaGroupLow(weeklyPct, shortPct);
                        const quotaText =
                          hasWeekly && hasShort
                            ? t('settings.models.harnesses.dualQuotaPct', {
                                weekly: Math.round(weeklyPct),
                                short: Math.round(shortPct),
                              })
                            : hasWeekly
                              ? t('settings.models.harnesses.weeklyQuotaPct', {
                                  pct: Math.round(weeklyPct),
                                })
                              : hasShort
                                ? t('settings.models.harnesses.shortQuotaPct', {
                                    pct: Math.round(shortPct),
                                  })
                                : '—';
                        return (
                          <span
                            key={q.group_name}
                            className={`mrank-quota-chip${low ? ' is-low' : ''}`}
                            data-testid={`harness-quota-${item.agent_type}-${q.group_name}`}
                          >
                            {q.group_name}: {quotaText}
                          </span>
                        );
                      })}
                    </div>
                  )}

                  {hasLocalRetryErr && (
                    <div className="mrank-row-inline-err" role="alert">
                      <AlertTriangle size={11} />
                      <span>{t('settings.models.errors.probeFailedRow')}</span>
                    </div>
                  )}

                  <div
                    className="mrank-probe-summary"
                    data-testid={`harness-summary-${item.agent_type}`}
                  >
                    {plainSummary}
                  </div>

                  {isOpen && (
                    <pre
                      className="mrank-probe-detail"
                      data-testid={`harness-receipt-${item.agent_type}`}
                      onClick={(e) => e.stopPropagation()}
                    >
                      {hasRealProbeReceipt
                        ? buildExpandedProbeReceipt(item)
                        : t('settings.models.harnesses.noReceiptExpanded')}
                    </pre>
                  )}
                </div>
              );
            })}
          </div>
        ) : (
          <div className="mrank-sub-empty">{t('settings.models.harnesses.empty')}</div>
        )}

        <div className="mrank-builtin-row" data-testid="harness-builtin-coreagent">
          <div className="mrank-builtin-row-l">
            <Cpu size={13} strokeWidth={1.7} />
            <b>{builtinHarness?.display_name || 'CoreAgent'}</b>
            <span className="s-kind">{t('settings.models.harnesses.builtinBadge')}</span>
            <span>{t('settings.models.harnesses.builtinDesc')}</span>
          </div>
          <div className="mrank-builtin-row-r">
            <span className={`mrank-src-pill ${hasCoreApiProfile ? 'is-api' : 'is-off'}`}>
              {hasCoreApiProfile
                ? t('settings.models.binding.profileApi')
                : t('settings.models.binding.unbound')}
            </span>
            <span className="mrank-hcard-model" data-testid="harness-coreagent-binding">
              {hasCoreApiProfile
                ? rawCoreProfileName
                : t('settings.models.binding.unboundApiProfile')}
            </span>
          </div>
        </div>
      </div>
    </section>
  );
}
