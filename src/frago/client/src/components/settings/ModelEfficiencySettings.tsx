/**
 * Settings ▸ Models & Efficiency (#/settings?tab=models / #/settings/models).
 *
 * 1:1 还原视觉主审确认的 4 大区块、双主题对称令牌与唯一主绿按钮克制原则：
 * - Top: Degraded/SWR Alert (conditional) + Meta & Control Bar (ONLY solid green CTA on screen)
 * - Zone A: Local Harness Official Subscription Probe & Binding Status (2×2 + CoreAgent row)
 * - Zone B: Daily Model Capability & Efficiency Ranking Table + hard-isolated Unavailable drawer
 * - Zone C: Local Available Profile Connections (masked credentials)
 * - Zone D: Employee Clone Dispatch Efficiency Reference (2×2 cards synced with Zone B)
 * - Footbar: Machine source-of-truth & CLI read-only hint
 */

import { useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { AlertTriangle, CheckCircle2, Clock, RefreshCw, X } from 'lucide-react';
import type { GeneralSubTab } from './GeneralSettings';
import { useModelEfficiency } from './useModelEfficiency';
import HarnessSubscriptionSection from './HarnessSubscriptionSection';
import ModelRoutingLampBar from './ModelRoutingLampBar';
import ModelRankingTableSection from './ModelRankingTableSection';
import ProfileConnectionsSection from './ProfileConnectionsSection';
import CloneDispatchSection from './CloneDispatchSection';
import { formatShortTimestamp } from './modelEfficiencyHelpers';

interface ModelEfficiencySettingsProps {
  onOpenGeneralSubTab: (sub: GeneralSubTab) => void;
  onActiveModelCountChange?: (count: number) => void;
  onProxyAdvisoryBadgeChange?: (show: boolean) => void;
}

export default function ModelEfficiencySettings({
  onOpenGeneralSubTab,
  onActiveModelCountChange,
  onProxyAdvisoryBadgeChange,
}: ModelEfficiencySettingsProps) {
  const { t } = useTranslation();
  const {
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
    subscriptions,
    rankings,
    routingLamp,
    proxyAdvisory,
    proxyAdvisoryShowBadge,
    connections,
    readyItems,
    unavailableItems,
    activeModelCount,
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
  } = useModelEfficiency();

  const [highlightedKey, setHighlightedKey] = useState<string | null>(null);
  const [expandedKey, setExpandedKey] = useState<string | null>(null);

  useEffect(() => {
    if (!loading && !initialLoadErrorCode) {
      onActiveModelCountChange?.(activeModelCount);
    }
  }, [activeModelCount, initialLoadErrorCode, loading, onActiveModelCountChange]);

  useEffect(() => {
    if (!loading) {
      onProxyAdvisoryBadgeChange?.(proxyAdvisoryShowBadge);
    }
  }, [loading, onProxyAdvisoryBadgeChange, proxyAdvisoryShowBadge]);

  const handleToggleRowExpand = (candidateKey: string) => {
    setExpandedKey((prev) => (prev === candidateKey ? null : candidateKey));
    setHighlightedKey(candidateKey);
  };

  const handleSelectDispatchCandidate = (candidateKey: string) => {
    setHighlightedKey(candidateKey);
    setExpandedKey(candidateKey);
  };

  const totalExternalCount = externalHarnesses.length;
  const availableProfileCount = connections?.connections
    ? connections.connections.filter(
        (p) => p.kind === 'endpoint' && Boolean(p.api_key_masked),
      ).length
    : (rankings?.summary?.profile_count ?? 0);

  if (loading) {
    return (
      <div className="mrank-wrap" data-testid="mrank-loading">
        <div className="mrank-meta-bar mrank-skel-bar" aria-busy="true">
          <span>{t('settings.models.loading')}</span>
        </div>
        <div className="mrank-skel-grid">
          <div className="mrank-skel-card" />
          <div className="mrank-skel-card" />
        </div>
        <div className="mrank-skel-table" />
      </div>
    );
  }

  if (initialLoadErrorCode && !rankings && !subscriptions) {
    return (
      <div className="mrank-wrap" data-testid="mrank-initial-error">
        <div className="salert err" role="alert">
          <AlertTriangle size={14} />
          <div className="mrank-alert-body">
            <span>{t('settings.models.errors.loadFailed')}</span>
          </div>
          <button type="button" className="dt-set-link" onClick={() => void reloadAll()}>
            <RefreshCw size={12} />
            <span>{t('settings.models.retry')}</span>
          </button>
        </div>
      </div>
    );
  }

  const isNeverProbed = Boolean(
    subscriptions?.never_probed ||
      rankings?.status === 'never_probed' ||
      rankings?.status === 'never' ||
      !rankings?.generated_at,
  );

  const lastUpdatedText = rankings?.generated_at
    ? formatShortTimestamp(rankings.generated_at)
    : subscriptions?.snapshot_at
      ? formatShortTimestamp(subscriptions.snapshot_at)
      : t('settings.models.meta.neverUpdated');

  return (
    <div className="mrank-wrap" data-testid="model-efficiency-settings">
      {refreshErrorCode && (
        <div className="salert err" role="alert" data-testid="mrank-refresh-error-banner">
          <AlertTriangle size={14} className="mrank-alert-ico" />
          <div className="mrank-alert-body">
            <span>
              {refreshErrorCode === 'poll_timeout'
                ? t('settings.models.errors.pollTimeoutSwr')
                : t('settings.models.errors.refreshFailedSwr')}
            </span>
          </div>
          <button
            type="button"
            className="mrank-alert-close"
            aria-label={t('settings.models.dismiss')}
            onClick={dismissRefreshNotice}
          >
            <X size={13} />
          </button>
        </div>
      )}

      {!refreshErrorCode && refreshCompletedAt !== null && (
        <div className="salert ok" role="status" data-testid="mrank-refresh-ok-banner">
          <CheckCircle2 size={14} className="mrank-alert-ico" />
          <div className="mrank-alert-body">
            <span>{t('settings.models.meta.refreshDone')}</span>
          </div>
          <button
            type="button"
            className="mrank-alert-close"
            aria-label={t('settings.models.dismiss')}
            onClick={dismissRefreshNotice}
          >
            <X size={13} />
          </button>
        </div>
      )}

      {!isNeverProbed && degradedHarnesses.length > 0 && (
        <div className="salert warn" role="status" data-testid="mrank-degraded-banner">
          <AlertTriangle size={14} className="mrank-alert-ico mrank-warn-ico" />
          <div className="mrank-alert-body">
            <span>
              {t('settings.models.meta.degradedBanner', {
                names: degradedHarnesses.map((h) => h.display_name).join('、'),
              })}
            </span>
          </div>
        </div>
      )}

      {!isNeverProbed && rankings?.stale && !refreshing && (
        <div className="salert warn" role="status" data-testid="mrank-stale-banner">
          <Clock size={14} className="mrank-alert-ico mrank-warn-ico" />
          <div className="mrank-alert-body">
            <span>{t('settings.models.meta.staleNotice')}</span>
          </div>
        </div>
      )}

      {/* Top Meta & Control Bar (ONLY solid brand-green button on screen) */}
      <div className="mrank-meta-bar" data-testid="mrank-meta-bar">
        <div className="mrank-meta-items">
          <span className="mrank-meta-item">
            <Clock size={13} />
            <span>
              {t('settings.models.meta.scheduleLabel')} · {t('settings.models.meta.lastLabel')}{' '}
              <b>{lastUpdatedText}</b>
            </span>
          </span>
          <span className="mrank-meta-sep" aria-hidden="true" />
          <span className="mrank-meta-item">
            <span>{t('settings.models.meta.officialSubs')}</span>
            <b data-testid="mrank-meta-sub-count">
              {totalExternalCount > 0 ? `${subscribedCount} / ${totalExternalCount}` : '—'}
            </b>
          </span>
          <span className="mrank-meta-sep" aria-hidden="true" />
          <span className="mrank-meta-item">
            <span>{t('settings.models.meta.availableProfiles')}</span>
            <b data-testid="mrank-meta-profile-count">{availableProfileCount}</b>
          </span>
          <span className="mrank-meta-sep" aria-hidden="true" />
          <span className="mrank-meta-item">
            <span>{t('settings.models.meta.rankedModels')}</span>
            <b data-testid="mrank-meta-active-count">{activeModelCount}</b>
          </span>
        </div>

        <button
          type="button"
          className="mrank-primary-btn"
          data-testid="mrank-refresh-btn"
          disabled={refreshing}
          onClick={() => void triggerFullRefresh()}
        >
          <RefreshCw size={13} className={refreshing ? 'mrank-spin' : ''} />
          <span>
            {refreshing
              ? t('settings.models.meta.refreshingBtn')
              : t('settings.models.meta.refreshBtn')}
          </span>
        </button>
      </div>

      {/* Runtime Model Routing Status Lamp (Top Bar下方, Zone A 上方) */}
      <ModelRoutingLampBar
        routingLamp={routingLamp}
        proxyAdvisory={proxyAdvisory}
        recheckingProxyAdvisory={recheckingProxyAdvisory}
        proxyAdvisoryErrorCode={proxyAdvisoryErrorCode}
        onRecheckProxy={() => void recheckProxy()}
        onDismissProxyAdvisoryNotice={dismissProxyAdvisoryNotice}
        recommendations={rankings?.recommendations}
        readyItems={readyItems}
        neverProbed={isNeverProbed}
        isZeroConfig={isZeroConfig}
        clearingSignalKeys={clearingSignalKeys}
        cooldownErrorCode={cooldownErrorCode}
        cooldownClearFeedback={cooldownClearFeedback}
        onClearSignals={(target) => void clearQuotaSignals(target)}
        onDismissCooldownNotice={dismissCooldownNotice}
        onJumpToProfiles={() => onOpenGeneralSubTab('profiles')}
      />

      {/* Zone A */}
      <HarnessSubscriptionSection
        externalHarnesses={externalHarnesses}
        builtinHarness={builtinHarness}
        mainHarness={routingLamp?.main_harness}
        harnessBindings={connections?.harnesses}
        roleBindings={connections?.bindings}
        neverProbed={isNeverProbed}
        probingHarnesses={probingHarnesses}
        harnessErrorCodes={harnessErrorCodes}
        onRetryHarness={(agent) => void retryHarnessProbe(agent)}
        onJumpToHarnesses={() => onOpenGeneralSubTab('harnesses')}
      />

      {/* Zone B */}
      <ModelRankingTableSection
        readyItems={readyItems}
        unavailableItems={unavailableItems}
        isZeroConfig={isZeroConfig}
        isAllUnsubscribed={isAllUnsubscribed}
        refreshing={refreshing}
        highlightedKey={highlightedKey}
        expandedKey={expandedKey}
        onToggleExpand={handleToggleRowExpand}
        onTriggerRefresh={() => void triggerFullRefresh()}
        onJumpToProfiles={() => onOpenGeneralSubTab('profiles')}
        onJumpToHarnesses={() => onOpenGeneralSubTab('harnesses')}
      />

      {/* Zone C */}
      <ProfileConnectionsSection
        connections={connections}
        proxyAdvisory={proxyAdvisory}
        readyItems={readyItems}
        onJumpToProfiles={() => onOpenGeneralSubTab('profiles')}
      />

      {/* Zone D */}
      <CloneDispatchSection
        recommendations={rankings?.recommendations}
        readyItems={readyItems}
        highlightedKey={highlightedKey}
        onSelectCandidate={handleSelectDispatchCandidate}
      />

      {/* Bottom Machine Source-of-Truth Footbar */}
      <footer className="mrank-footbar" data-testid="mrank-footbar">
        <span>{t('settings.models.footbar.cacheAndCli')}</span>
        <span>{t('settings.models.footbar.readOnlyNote')}</span>
      </footer>
    </div>
  );
}
