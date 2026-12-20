/**
 * Zone B — Daily Model Capability & Efficiency Ranking Table.
 * - Source segmented filter (All / Official Subscription / Profile API)
 * - Sort segmented control (Efficiency / Capability / Speed)
 * - 6-column table with integer capability score + neutral bar, tok/s + TTFT,
 *   efficiency score + #1 micro-tag (no stock arrows), plain-language clone tier
 * - Click-to-expand 4-dimension breakdown & copyable clone CLI command
 * - Default-collapsed hard-isolated "Unsubscribed or Unavailable" section
 */

import { Fragment, useMemo, useState } from 'react';
import { useTranslation } from 'react-i18next';
import {
  ArrowRight,
  BarChart3,
  Check,
  ChevronDown,
  ChevronRight,
  Copy,
  Eye,
  RefreshCw,
} from 'lucide-react';
import type {
  ModelRankingItem,
  ModelRankingUnavailableItem,
} from '@/types/api';
import {
  buildCloneCommand,
  extractFourDimensions,
  filterRankingItems,
  formatEfficiencyScore,
  formatIntegerScore,
  formatRankIndex,
  formatShortTimestamp,
  formatTps,
  formatTtft,
  isOfficialSourceKind,
  primaryTierCode,
  sortRankingItems,
  type RankingSortBy,
  type RankingSourceFilter,
} from './modelEfficiencyHelpers';

interface ModelRankingTableSectionProps {
  readyItems: ModelRankingItem[];
  unavailableItems: ModelRankingUnavailableItem[];
  isZeroConfig: boolean;
  isAllUnsubscribed: boolean;
  refreshing: boolean;
  highlightedKey: string | null;
  expandedKey: string | null;
  onToggleExpand: (candidateKey: string) => void;
  onTriggerRefresh: () => void;
  onJumpToProfiles: () => void;
  onJumpToHarnesses: () => void;
}

export default function ModelRankingTableSection({
  readyItems,
  unavailableItems,
  isZeroConfig,
  isAllUnsubscribed,
  refreshing,
  highlightedKey,
  expandedKey,
  onToggleExpand,
  onTriggerRefresh,
  onJumpToProfiles,
  onJumpToHarnesses,
}: ModelRankingTableSectionProps) {
  const { t } = useTranslation();
  const [sourceFilter, setSourceFilter] = useState<RankingSourceFilter>('all');
  const [sortBy, setSortBy] = useState<RankingSortBy>('efficiency');
  const [showUnavailable, setShowUnavailable] = useState(false);
  const [copiedKey, setCopiedKey] = useState<string | null>(null);

  const counts = useMemo(() => {
    let official = 0;
    let profile = 0;
    for (const item of readyItems) {
      if (isOfficialSourceKind(item.source_kind)) official += 1;
      else if (item.source_kind === 'profile_api') profile += 1;
    }
    return { all: readyItems.length, official, profile };
  }, [readyItems]);

  const displayedItems = useMemo(() => {
    const filtered = filterRankingItems(readyItems, sourceFilter);
    return sortRankingItems(filtered, sortBy);
  }, [readyItems, sourceFilter, sortBy]);

  const handleCopyCommand = (key: string, cmd: string) => {
    if (typeof navigator !== 'undefined' && navigator.clipboard?.writeText) {
      void navigator.clipboard.writeText(cmd).catch(() => {});
    }
    setCopiedKey(key);
    setTimeout(() => {
      setCopiedKey((prev) => (prev === key ? null : prev));
    }, 1800);
  };

  const getTierLabel = (item: ModelRankingItem): string => {
    const code = primaryTierCode(item);
    return t(`settings.models.ranking.tiers.${code}`);
  };

  const getEffTagLabel = (item: ModelRankingItem, idx: number): string => {
    if (idx === 0 && sortBy === 'efficiency') {
      return t('settings.models.ranking.effTag.champion');
    }
    const code = primaryTierCode(item);
    return t(`settings.models.ranking.effTag.${code}`);
  };

  const getUnavailableReasonLabel = (code: string): string => {
    const known = [
      'unsubscribed',
      'api_key_only',
      'not_installed',
      'probe_timeout',
      'probe_error',
      'no_key',
      'retired',
      'asr_excluded',
      'unreachable',
    ];
    if (known.includes(code)) {
      return t(`settings.models.unavailable.reasons.${code}`);
    }
    return t('settings.models.unavailable.reasons.other');
  };

  return (
    <section className="mrank-card" data-testid="mrank-zone-ranking">
      <div className="mrank-card-hd">
        <div>
          <h3>
            <BarChart3 size={14} strokeWidth={1.7} />
            <span>{t('settings.models.ranking.title')}</span>
          </h3>
          <p className="mrank-card-sub">{t('settings.models.ranking.subtitle')}</p>
        </div>
      </div>

      <div className="mrank-card-bd">
        {isZeroConfig ? (
          <div className="mrank-empty" data-testid="mrank-empty-zero-config">
            <p className="mrank-empty-title">{t('settings.models.empty.zeroConfigTitle')}</p>
            <p className="mrank-empty-desc">{t('settings.models.empty.zeroConfigDesc')}</p>
            <div className="mrank-empty-actions">
              <button
                type="button"
                className="mrank-btn-secondary"
                disabled={refreshing}
                onClick={onTriggerRefresh}
              >
                <RefreshCw size={13} className={refreshing ? 'mrank-spin' : ''} />
                <span>{t('settings.models.empty.runFirstProbe')}</span>
              </button>
              <button
                type="button"
                className="dt-set-link"
                onClick={onJumpToProfiles}
              >
                <span>{t('settings.models.empty.gotoProfiles')}</span>
                <ArrowRight size={12} />
              </button>
            </div>
          </div>
        ) : (
          <>
            <div className="mrank-toolbar">
              <div className="ui-seg-group" role="tablist" aria-label={t('settings.models.ranking.filterAria')}>
                {(
                  [
                    { id: 'all', label: t('settings.models.ranking.filterAll'), count: counts.all },
                    {
                      id: 'official',
                      label: t('settings.models.ranking.filterOfficial'),
                      count: counts.official,
                    },
                    {
                      id: 'profile',
                      label: t('settings.models.ranking.filterProfile'),
                      count: counts.profile,
                    },
                  ] as const
                ).map((tab) => (
                  <button
                    key={tab.id}
                    type="button"
                    role="tab"
                    aria-selected={sourceFilter === tab.id}
                    data-testid={`mrank-filter-${tab.id}`}
                    className={`ui-seg-pill${sourceFilter === tab.id ? ' ui-seg-pill--active' : ''}`}
                    onClick={() => setSourceFilter(tab.id)}
                  >
                    <span>{tab.label}</span>
                    <span className="ui-seg-count">{tab.count}</span>
                  </button>
                ))}
              </div>

              <div className="ui-seg-group" role="tablist" aria-label={t('settings.models.ranking.sortAria')}>
                {(
                  [
                    { id: 'efficiency', label: t('settings.models.ranking.sortEfficiency') },
                    { id: 'capability', label: t('settings.models.ranking.sortCapability') },
                    { id: 'speed', label: t('settings.models.ranking.sortSpeed') },
                  ] as const
                ).map((s) => (
                  <button
                    key={s.id}
                    type="button"
                    role="tab"
                    aria-selected={sortBy === s.id}
                    data-testid={`mrank-sort-${s.id}`}
                    className={`ui-seg-pill${sortBy === s.id ? ' ui-seg-pill--active' : ''}`}
                    onClick={() => setSortBy(s.id)}
                  >
                    <span>{s.label}</span>
                  </button>
                ))}
              </div>
            </div>

            {displayedItems.length === 0 ? (
              <div
                className="mrank-empty"
                data-testid={
                  readyItems.length === 0 && isAllUnsubscribed
                    ? 'mrank-empty-all-unsubscribed'
                    : 'mrank-empty-filtered'
                }
              >
                <p className="mrank-empty-title">
                  {readyItems.length === 0 && isAllUnsubscribed
                    ? t('settings.models.empty.allUnsubscribedTitle')
                    : t('settings.models.empty.filteredTitle')}
                </p>
                <p className="mrank-empty-desc">
                  {readyItems.length === 0 && isAllUnsubscribed
                    ? t('settings.models.empty.allUnsubscribedDesc')
                    : t('settings.models.empty.filteredDesc')}
                </p>
                {readyItems.length === 0 && (
                  <div className="mrank-empty-actions">
                    <button
                      type="button"
                      className="dt-set-link"
                      onClick={onJumpToProfiles}
                    >
                      <span>{t('settings.models.empty.gotoProfiles')}</span>
                      <ArrowRight size={12} />
                    </button>
                    <button
                      type="button"
                      className="dt-set-link"
                      onClick={onJumpToHarnesses}
                    >
                      <span>{t('settings.models.harnesses.adjustLink')}</span>
                      <ArrowRight size={12} />
                    </button>
                  </div>
                )}
              </div>
            ) : (
              <div className="mrank-tbl-wrap">
                <table className="mrank-tbl" data-testid="mrank-ranking-table">
                  <colgroup>
                    <col className="mrank-col-rk" />
                    <col className="mrank-col-model" />
                    <col className="mrank-col-cap" />
                    <col className="mrank-col-spd" />
                    <col className="mrank-col-eff" />
                    <col className="mrank-col-tier" />
                  </colgroup>
                  <thead>
                    <tr>
                      <th>#</th>
                      <th>{t('settings.models.ranking.colModel')}</th>
                      <th>{t('settings.models.ranking.colCapability')}</th>
                      <th>{t('settings.models.ranking.colSpeed')}</th>
                      <th>{t('settings.models.ranking.colEfficiency')}</th>
                      <th>{t('settings.models.ranking.colTier')}</th>
                    </tr>
                  </thead>
                  <tbody>
                    {displayedItems.map((item, idx) => {
                      const isExpanded = expandedKey === item.candidate_key;
                      const isHighlighted = highlightedKey === item.candidate_key;
                      const isOfficial = isOfficialSourceKind(item.source_kind);
                      const capPct =
                        typeof item.capability_score === 'number'
                          ? Math.max(0, Math.min(100, Math.round(item.capability_score)))
                          : 0;
                      const cmd = buildCloneCommand(item);
                      const dims = extractFourDimensions(item);
                      const harnessesText = (item.compatible_harnesses ?? []).join(' / ');

                      return (
                        <Fragment key={item.candidate_key}>
                          <tr
                            data-testid={`mrank-row-${item.candidate_key}`}
                            className={`mrank-row${isHighlighted ? ' is-hl' : ''}${isExpanded ? ' is-open' : ''}`}
                            onClick={() => onToggleExpand(item.candidate_key)}
                            tabIndex={0}
                            aria-expanded={isExpanded}
                            onKeyDown={(e) => {
                              if (e.key === 'Enter' || e.key === ' ') {
                                e.preventDefault();
                                onToggleExpand(item.candidate_key);
                              }
                            }}
                          >
                            <td data-label="#">
                              <span className={`mrank-rk${idx < 3 ? ' is-top' : ''}`}>
                                {formatRankIndex(idx)}
                              </span>
                            </td>
                            <td
                              className="mrank-td-model"
                              data-label={t('settings.models.ranking.colModel')}
                            >
                              <div className="mrank-mname-row">
                                <span className="mrank-mname" title={item.model_id}>
                                  {item.model_id}
                                </span>
                                {item.supports_vision && (
                                  <span
                                    className="mrank-vision-tag"
                                    title={t('settings.models.ranking.supportsVision')}
                                  >
                                    <Eye size={11} />
                                  </span>
                                )}
                              </div>
                              <div className="mrank-msub">
                                <span
                                  className={`mrank-src-pill ${isOfficial ? 'is-official' : 'is-api'}`}
                                  title={
                                    isOfficial
                                      ? `${t('settings.models.ranking.officialTag')} · ${item.primary_harness || item.source_label || ''}`
                                      : `Profile API · ${item.profile_name || item.source_label || ''}`
                                  }
                                >
                                  {isOfficial
                                    ? `${t('settings.models.ranking.officialTag')} · ${item.primary_harness || item.source_label || ''}`
                                    : `Profile API · ${item.profile_name || item.source_label || ''}`}
                                </span>
                                {!isOfficial && item.api_key_masked && (
                                  <span
                                    className="mrank-key-inline"
                                    data-testid={`mrank-row-key-${item.candidate_key}`}
                                  >
                                    {item.api_key_masked}
                                  </span>
                                )}
                                {harnessesText && (
                                  <span className="mrank-compat-txt">{harnessesText}</span>
                                )}
                              </div>
                            </td>
                            <td data-label={t('settings.models.ranking.colCapability')}>
                              <div className="mrank-cap-cell">
                                <span className="mrank-cap-num">
                                  {formatIntegerScore(item.capability_score)}
                                </span>
                                <span className="mrank-bar" aria-hidden="true">
                                  <i style={{ width: `${capPct}%` }} />
                                </span>
                              </div>
                            </td>
                            <td data-label={t('settings.models.ranking.colSpeed')}>
                              <div className="mrank-spd-stack">
                                <div className="mrank-spd">{formatTps(item.tps)}</div>
                                <div className="mrank-spd-sub">{formatTtft(item.ttft_ms)}</div>
                              </div>
                            </td>
                            <td data-label={t('settings.models.ranking.colEfficiency')}>
                              <div className="mrank-eff-wrap">
                                <span className="mrank-eff-num">
                                  {formatEfficiencyScore(item.efficiency_score)}
                                </span>
                                <span
                                  className={`mrank-eff-tag${idx === 0 && sortBy === 'efficiency' ? ' is-best' : ''}`}
                                >
                                  {getEffTagLabel(item, idx)}
                                </span>
                              </div>
                            </td>
                            <td data-label={t('settings.models.ranking.colTier')}>
                              <span className="mrank-tier-txt">{getTierLabel(item)}</span>
                            </td>
                          </tr>

                          {isExpanded && (
                            <tr
                              className="mrank-expand-tr"
                              data-testid={`mrank-expand-${item.candidate_key}`}
                            >
                              <td colSpan={6}>
                                <div className="mrank-expand-box">
                                  <div className="mrank-dims">
                                    {dims.map((dim) => (
                                      <div key={dim.key} className="mrank-dim">
                                        <span>{t(`settings.models.ranking.dims.${dim.key}`)}</span>
                                        <b>
                                          {dim.score !== null ? `${dim.score} / 100` : '—'}
                                        </b>
                                      </div>
                                    ))}
                                  </div>
                                  <div className="mrank-cli-hint">
                                    <div className="mrank-cli-cmd-wrap">
                                      <span className="mrank-cli-label">
                                        {t('settings.models.ranking.cloneCmdLabel')}
                                      </span>
                                      <code className="mrank-cli-code">{cmd}</code>
                                      <button
                                        type="button"
                                        className="mrank-copy-btn"
                                        data-testid={`mrank-copy-cmd-${item.candidate_key}`}
                                        onClick={(e) => {
                                          e.stopPropagation();
                                          handleCopyCommand(item.candidate_key, cmd);
                                        }}
                                      >
                                        {copiedKey === item.candidate_key ? (
                                          <>
                                            <Check size={11} />
                                            <span>{t('settings.models.copied')}</span>
                                          </>
                                        ) : (
                                          <>
                                            <Copy size={11} />
                                            <span>{t('settings.models.copy')}</span>
                                          </>
                                        )}
                                      </button>
                                    </div>
                                    {item.probed_at && (
                                      <span className="mrank-probed-ts">
                                        {t('settings.models.ranking.probedAt', {
                                          time: formatShortTimestamp(item.probed_at),
                                        })}
                                      </span>
                                    )}
                                  </div>
                                </div>
                              </td>
                            </tr>
                          )}
                        </Fragment>
                      );
                    })}
                  </tbody>
                </table>
              </div>
            )}
          </>
        )}

        {unavailableItems.length > 0 && (
          <div className="mrank-unavail-wrap" data-testid="mrank-unavailable-section">
            <button
              type="button"
              className="mrank-unavail-toggle"
              aria-expanded={showUnavailable}
              data-testid="toggle-unavailable-models"
              onClick={() => setShowUnavailable((v) => !v)}
            >
              {showUnavailable ? <ChevronDown size={13} /> : <ChevronRight size={13} />}
              <span>
                {t('settings.models.unavailable.title', { count: unavailableItems.length })}
              </span>
              <span className="mrank-unavail-hint">
                {t('settings.models.unavailable.ironRuleHint')}
              </span>
            </button>

            {showUnavailable && (
              <div className="mrank-unavail-list" data-testid="mrank-unavailable-list">
                {unavailableItems.map((u) => (
                  <div key={u.candidate_key} className="mrank-unavail-row">
                    <div className="mrank-unavail-main">
                      <span className="mrank-unavail-name">
                        {u.model_id || u.display_name}
                      </span>
                      {u.source_label && (
                        <span className="s-kind">{u.source_label}</span>
                      )}
                      {u.api_key_masked && (
                        <span className="mrank-key-inline">{u.api_key_masked}</span>
                      )}
                    </div>
                    <div className="mrank-unavail-meta">
                      <span className="mrank-role-chip is-idle">
                        {getUnavailableReasonLabel(u.unavailable_reason_code)}
                      </span>
                      <button
                        type="button"
                        className="mrank-unavail-link"
                        onClick={
                          u.source_kind === 'official_subscription'
                            ? onJumpToHarnesses
                            : onJumpToProfiles
                        }
                      >
                        {t('settings.models.unavailable.configure')}
                      </button>
                    </div>
                  </div>
                ))}
              </div>
            )}
          </div>
        )}
      </div>
    </section>
  );
}
