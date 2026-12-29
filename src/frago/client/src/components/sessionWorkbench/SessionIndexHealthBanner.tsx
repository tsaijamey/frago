/**
 * SessionIndexHealthBanner — 双壳共用「会话列表同步滞后」柔和琥珀轻提示条（PM-RELEASE-20261229-TOP1-INDEX-LIVENESS-1）。
 *
 * - variant="rail"：经典 1.0 左栏 `.rail-top` 正下方固定槽位（紧凑双行，288px 窄栏零省略号裁切）；
 * - variant="os2"：OS 2.0 既有全局轻横幅槽 `.v2-banner-slot`（L1/L2 全覆盖，单行 36px 磨砂柔和琥珀条）；
 * - 健康态且无恢复确认时严格返回 null，确保零 DOM 占位与 `.v2-banner-slot:empty` 零高度。
 */

import { CheckCircle2, RefreshCw, X } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import type { SessionIndexHealthSnapshot } from '@/ontology/runtime';

export interface SessionIndexHealthBannerProps {
  variant: 'rail' | 'os2';
  health: SessionIndexHealthSnapshot | null;
  syncing: boolean;
  recovered?: boolean;
  onTriggerSync: () => void;
  onDismissRecovered?: () => void;
}

function formatLagHeadline(
  health: SessionIndexHealthSnapshot,
  syncing: boolean,
  t: (key: string, opts?: Record<string, unknown>) => string
): string {
  if (syncing || health.status === 'syncing') {
    return t('workbench.indexHealth.syncingTitle');
  }
  const lagSec = health.lag_seconds;
  if (typeof lagSec === 'number' && Number.isFinite(lagSec) && lagSec > 0) {
    const hours = Math.floor(lagSec / 3600);
    if (hours >= 24) {
      const days = Math.max(1, Math.round(lagSec / 86400));
      return t('workbench.indexHealth.lagTitleHoursDays', { hours, days });
    }
    if (hours >= 1) {
      return t('workbench.indexHealth.lagTitleHours', { hours });
    }
    const minutes = Math.max(1, Math.floor(lagSec / 60));
    return t('workbench.indexHealth.lagTitleMinutes', { minutes });
  }
  return t('workbench.indexHealth.lagTitleGeneric');
}

function formatLagSubline(
  health: SessionIndexHealthSnapshot,
  t: (key: string, opts?: Record<string, unknown>) => string
): string {
  if (health.reason_code === 'index.syncDisabled') {
    return t('workbench.indexHealth.subDisabled');
  }
  if (health.reason_code === 'index.pollError') {
    return t('workbench.indexHealth.subPollError');
  }
  if (health.ledger_cursor_lagging) {
    if (
      typeof health.ledger_unclaimed_ratio_pct === 'number' &&
      health.ledger_unclaimed_ratio_pct > 0
    ) {
      return t('workbench.indexHealth.subLedgerLagging', {
        pct: Math.round(health.ledger_unclaimed_ratio_pct),
      });
    }
    return t('workbench.indexHealth.subLedgerLaggingPlain');
  }
  if (
    typeof health.missing_session_estimate === 'number' &&
    health.missing_session_estimate > 0
  ) {
    return t('workbench.indexHealth.subMissingSessions', {
      n: health.missing_session_estimate,
    });
  }
  return '';
}

export default function SessionIndexHealthBanner({
  variant,
  health,
  syncing,
  recovered = false,
  onTriggerSync,
  onDismissRecovered,
}: SessionIndexHealthBannerProps) {
  const { t } = useTranslation();

  if (!health && !recovered) {
    return null;
  }

  if (recovered && !health) {
    if (variant === 'os2') {
      return (
        <div
          className="v2-index-lag-banner is-recovered"
          role="status"
          aria-live="polite"
          data-testid="os2-index-health-banner"
          data-status="recovered"
        >
          <span className="v2-ilb-main">
            <CheckCircle2 size={14} strokeWidth={2} className="v2-ilb-ok-ic" aria-hidden="true" />
            <span className="v2-ilb-title">{t('workbench.indexHealth.recoveredTitle')}</span>
          </span>
          {onDismissRecovered ? (
            <button
              type="button"
              className="v2-ilb-btn"
              data-testid="os2-index-health-dismiss"
              onClick={onDismissRecovered}
            >
              <X size={12} strokeWidth={2} aria-hidden="true" />
              <span>{t('workbench.indexHealth.dismissRecovered')}</span>
            </button>
          ) : null}
        </div>
      );
    }

    return (
      <div className="rail-index-lag-slot shrink-0" data-testid="rail-index-health-slot">
        <div
          className="rail-index-lag is-recovered"
          role="status"
          aria-live="polite"
          data-testid="rail-index-health-banner"
          data-status="recovered"
        >
          <div className="rail-ilb-r1">
            <CheckCircle2 size={13} strokeWidth={2} className="rail-ilb-ok-ic" aria-hidden="true" />
            <span className="rail-ilb-title">{t('workbench.indexHealth.recoveredTitle')}</span>
            {onDismissRecovered ? (
              <button
                type="button"
                className="rail-ilb-dismiss"
                data-testid="rail-index-health-dismiss"
                aria-label={t('workbench.indexHealth.dismissRecovered')}
                onClick={onDismissRecovered}
              >
                <X size={12} strokeWidth={2} />
              </button>
            ) : null}
          </div>
        </div>
      </div>
    );
  }

  if (!health) return null;

  const headline = formatLagHeadline(health, syncing, t);
  const subline = formatLagSubline(health, t);
  const isolatedText =
    typeof health.stalled_total_count === 'number' && health.stalled_total_count > 0
      ? t('workbench.indexHealth.subIsolated', { n: health.stalled_total_count })
      : '';

  if (variant === 'os2') {
    return (
      <div
        className={`v2-index-lag-banner ${syncing ? 'is-syncing' : ''}`}
        role="status"
        aria-live="polite"
        data-testid="os2-index-health-banner"
        data-status={health.status}
      >
        <div className="v2-ilb-main">
          <span className="v2-ilb-dot" aria-hidden="true" />
          <span className="v2-ilb-title">{headline}</span>
          {subline ? (
            <>
              <span className="v2-ilb-sep" aria-hidden="true">
                ·
              </span>
              <span className="v2-ilb-sub">{subline}</span>
            </>
          ) : null}
          {isolatedText ? (
            <>
              <span className="v2-ilb-sep" aria-hidden="true">
                ·
              </span>
              <span className="v2-ilb-sub">{isolatedText}</span>
            </>
          ) : null}
        </div>
        {health.can_trigger_sync ? (
          <button
            type="button"
            className="v2-ilb-btn"
            data-testid="os2-index-health-sync-btn"
            disabled={syncing}
            onClick={onTriggerSync}
          >
            <RefreshCw
              size={12}
              strokeWidth={1.9}
              className={syncing ? 'animate-spin' : undefined}
              aria-hidden="true"
            />
            <span>
              {syncing
                ? t('workbench.indexHealth.syncing')
                : t('workbench.indexHealth.syncNow')}
            </span>
          </button>
        ) : null}
      </div>
    );
  }

  return (
    <div className="rail-index-lag-slot shrink-0" data-testid="rail-index-health-slot">
      <div
        className={`rail-index-lag ${syncing ? 'is-syncing' : ''}`}
        role="status"
        aria-live="polite"
        data-testid="rail-index-health-banner"
        data-status={health.status}
      >
        <div className="rail-ilb-r1">
          <span className="rail-ilb-dot" aria-hidden="true" />
          <span className="rail-ilb-title">{headline}</span>
        </div>
        <div className="rail-ilb-r2">
          <span className="rail-ilb-sub">{subline || isolatedText}</span>
          {health.can_trigger_sync ? (
            <button
              type="button"
              className="rail-ilb-sync-btn"
              data-testid="rail-index-health-sync-btn"
              disabled={syncing}
              onClick={onTriggerSync}
            >
              <RefreshCw
                size={11}
                strokeWidth={1.9}
                className={syncing ? 'animate-spin' : undefined}
                aria-hidden="true"
              />
              <span>
                {syncing
                  ? t('workbench.indexHealth.syncing')
                  : t('workbench.indexHealth.syncNow')}
              </span>
            </button>
          ) : null}
        </div>
      </div>
    </div>
  );
}
