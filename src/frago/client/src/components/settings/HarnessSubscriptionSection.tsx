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
import type { HarnessBinding, HarnessSubscriptionItem } from '@/types/api';
import {
  isHarnessOfficiallySubscribed,
  isHarnessProbeDegraded,
} from '@/ontology/readonlyProjection';
import {
  buildExpandedProbeReceipt,
  formatProbeReceiptSummary,
} from './modelEfficiencyHelpers';
import type { ModelEfficiencyErrorCode } from './useModelEfficiency';

interface HarnessSubscriptionSectionProps {
  externalHarnesses: HarnessSubscriptionItem[];
  builtinHarness: HarnessSubscriptionItem | null;
  harnessBindings?: HarnessBinding[];
  probingHarnesses: ReadonlySet<string>;
  harnessErrorCodes: Record<string, ModelEfficiencyErrorCode>;
  onRetryHarness: (agentType: string) => void;
  onJumpToHarnesses: () => void;
}

export default function HarnessSubscriptionSection({
  externalHarnesses,
  builtinHarness,
  harnessBindings,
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
              const isDegraded = isHarnessProbeDegraded(item) || hasLocalRetryErr;
              const binding = bindingByAgent.get(item.agent_type);
              const protocolLabel = item.protocol_label || binding?.protocol_label || item.protocol || '';
              const modelOrProfileText =
                item.bound_model ||
                item.bound_profile_name ||
                binding?.main_native_model ||
                binding?.detected_native_model ||
                '—';
              const receiptSummary = formatProbeReceiptSummary(item);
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
                        const pct = q.weekly_remaining_pct;
                        const low = typeof pct === 'number' && pct < 20;
                        return (
                          <span
                            key={q.group_name}
                            className={`mrank-quota-chip${low ? ' is-low' : ''}`}
                          >
                            {q.group_name}:{' '}
                            {typeof pct === 'number'
                              ? t('settings.models.harnesses.weeklyQuotaPct', { pct })
                              : '—'}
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

                  <div className="mrank-probe-line">
                    <span className="mrank-probe-cmd">
                      $ {item.probe_command || `${item.agent_type} status`}
                    </span>
                    <span aria-hidden="true">→</span>
                    <span className="mrank-probe-out">
                      {receiptSummary || t('settings.models.harnesses.noReceiptYet')}
                    </span>
                  </div>

                  {isOpen && (
                    <pre
                      className="mrank-probe-detail"
                      data-testid={`harness-receipt-${item.agent_type}`}
                      onClick={(e) => e.stopPropagation()}
                    >
                      {buildExpandedProbeReceipt(item)}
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
            <span className="mrank-src-pill is-api">
              {t('settings.models.binding.profileApi')}
            </span>
            <span className="mrank-hcard-model">
              {builtinHarness?.bound_profile_name ||
                builtinHarness?.bound_model ||
                t('settings.models.binding.followProfile')}
            </span>
          </div>
        </div>
      </div>
    </section>
  );
}
