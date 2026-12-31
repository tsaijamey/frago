/**
 * Zone C — Local Available Profile Connections (Masked Credentials).
 * Strictly read-only 5-column table with Lock-prefixed masked keys, protocol channels,
 * availability & latency probe status, and neutral role/model count chips.
 */

import { useMemo } from 'react';
import { useTranslation } from 'react-i18next';
import { AlertTriangle, ArrowRight, KeyRound, Lock } from 'lucide-react';
import type {
  ConnectionsResponse,
  ModelRankingItem,
  ProfileItem,
  ProxyAdvisoryAffectedConnection,
  ProxyPathAdvisorySnapshot,
} from '@/types/api';
import { sanitizeEndpointHost } from '@/ontology/readonlyProjection';
import {
  formatLatencyMs,
  getProfileSafeMaskedKey,
  resolveProfileProtocols,
} from './modelEfficiencyHelpers';

interface ProfileConnectionsSectionProps {
  connections: ConnectionsResponse | null;
  proxyAdvisory?: ProxyPathAdvisorySnapshot | null;
  readyItems: ModelRankingItem[];
  onJumpToProfiles: () => void;
}

interface ProfileRowMeta {
  profile: ProfileItem;
  host: string;
  maskedKey: string;
  protocols: string[];
  rankedCount: number;
  bestTtftMs: number | null;
  roles: string[];
  status: 'ok' | 'retired' | 'no_key' | 'untested';
}

export default function ProfileConnectionsSection({
  connections,
  proxyAdvisory = null,
  readyItems,
  onJumpToProfiles,
}: ProfileConnectionsSectionProps) {
  const { t } = useTranslation();

  const affectedByProfileId = useMemo(() => {
    const map = new Map<string, ProxyAdvisoryAffectedConnection>();
    if (!proxyAdvisory || proxyAdvisory.status === 'ok') return map;
    for (const conn of proxyAdvisory.affected_connections) {
      if (conn.check_status !== 'migrated_ok') {
        map.set(conn.profile_id, conn);
      }
    }
    return map;
  }, [proxyAdvisory]);

  const rows = useMemo<ProfileRowMeta[]>(() => {
    const rawProfiles = (connections?.connections ?? []).filter((p) => p.kind !== 'official');
    const bindings = connections?.bindings ?? [];
    const harnesses = connections?.harnesses ?? [];

    return rawProfiles.map((profile) => {
      const host = sanitizeEndpointHost(profile.url) || profile.endpoint_type || '—';
      const maskedKey = getProfileSafeMaskedKey(profile);
      const protocols = resolveProfileProtocols(profile);

      const matchedRankings = readyItems.filter(
        (item) => item.source_kind === 'profile_api' && item.profile_id === profile.id,
      );
      const rankedCount = matchedRankings.length;
      const ttfts = matchedRankings
        .map((m) => m.ttft_ms)
        .filter((v): v is number => typeof v === 'number' && Number.isFinite(v) && v > 0);
      const bestTtftMs = ttfts.length > 0 ? Math.min(...ttfts) : null;

      const roleChips: string[] = [];
      for (const h of harnesses) {
        if (h.main_profile_id === profile.id) {
          roleChips.push(h.display_name);
        }
        if (h.worker_profile_id === profile.id && !roleChips.includes('Worker')) {
          roleChips.push('Worker');
        }
      }
      for (const b of bindings) {
        if (b.profile_id === profile.id) {
          if (b.role === 'lightagent') roleChips.push(t('settings.models.profiles.roleLightAgent'));
          else if (b.role === 'observer') roleChips.push(t('settings.models.profiles.roleObserver'));
          else if (b.role === 'coreagent' && !roleChips.includes('CoreAgent')) {
            roleChips.push('CoreAgent');
          } else if (b.role === 'asr') roleChips.push(t('settings.models.profiles.roleAsr'));
        }
      }

      let status: ProfileRowMeta['status'] = 'untested';
      if (profile.kind === 'workbuddy') {
        status = 'retired';
      } else if (profile.kind === 'endpoint' && !maskedKey) {
        status = 'no_key';
      } else if (rankedCount > 0 || bestTtftMs !== null) {
        status = 'ok';
      }

      return {
        profile,
        host,
        maskedKey,
        protocols,
        rankedCount,
        bestTtftMs,
        roles: roleChips,
        status,
      };
    });
  }, [connections, readyItems, t]);

  return (
    <section className="mrank-card" data-testid="mrank-zone-profiles">
      <div className="mrank-card-hd">
        <div>
          <h3>
            <KeyRound size={14} strokeWidth={1.7} />
            <span>{t('settings.models.profiles.title')}</span>
          </h3>
          <p className="mrank-card-sub">{t('settings.models.profiles.subtitle')}</p>
        </div>
        <button
          type="button"
          className="dt-set-link"
          data-testid="mrank-jump-profiles"
          onClick={onJumpToProfiles}
        >
          <span>{t('settings.models.profiles.manageLink')}</span>
          <ArrowRight size={12} />
        </button>
      </div>

      <div className="mrank-card-bd">
        {rows.length === 0 ? (
          <div className="mrank-sub-empty">{t('settings.models.profiles.empty')}</div>
        ) : (
          <div className="mrank-tbl-wrap">
            <table className="mrank-tbl mrank-ptbl" data-testid="mrank-profiles-table">
              <colgroup>
                <col className="mrank-pcol-name" />
                <col className="mrank-pcol-key" />
                <col className="mrank-pcol-proto" />
                <col className="mrank-pcol-avail" />
                <col className="mrank-pcol-roles" />
              </colgroup>
              <thead>
                <tr>
                  <th>{t('settings.models.profiles.colProfile')}</th>
                  <th>{t('settings.models.profiles.colKey')}</th>
                  <th>{t('settings.models.profiles.colProtocol')}</th>
                  <th>{t('settings.models.profiles.colStatus')}</th>
                  <th>{t('settings.models.profiles.colRoles')}</th>
                </tr>
              </thead>
              <tbody>
                {rows.map((row) => {
                  const affectedConn = affectedByProfileId.get(row.profile.id) ?? null;
                  const advBadgeText = affectedConn && proxyAdvisory
                    ? proxyAdvisory.severity === 'expired' || proxyAdvisory.status === 'expired'
                      ? t('settings.models.proxyAdvisory.rowBadgeExpired')
                      : proxyAdvisory.severity === 'urgent' && proxyAdvisory.days_remaining !== null
                        ? t('settings.models.proxyAdvisory.rowBadgeUrgent', {
                            date: proxyAdvisory.cutoff_date || '',
                            days: proxyAdvisory.days_remaining,
                          })
                        : t('settings.models.proxyAdvisory.rowBadgeAdvisory')
                    : null;
                  return (
                  <tr key={row.profile.id} data-testid={`mrank-profile-row-${row.profile.id}`}>
                    <td
                      className="mrank-td-profile"
                      data-label={t('settings.models.profiles.colProfile')}
                    >
                      <div className="mrank-pname-row">
                        <div className="mrank-pname" title={row.profile.name}>
                          {row.profile.name}
                        </div>
                        {advBadgeText && (
                          <span
                            className={`mrank-proxy-row-badge ${
                              proxyAdvisory?.severity === 'urgent' ||
                              proxyAdvisory?.severity === 'expired'
                                ? 'is-urgent'
                                : 'is-advisory'
                            }`}
                            data-testid={`mrank-profile-proxy-advisory-${row.profile.id}`}
                          >
                            {advBadgeText}
                          </span>
                        )}
                      </div>
                      <div className="mrank-phost" title={row.host}>
                        {row.host}
                      </div>
                    </td>
                    <td data-label={t('settings.models.profiles.colKey')}>
                      <span
                        className="mrank-key-mask"
                        data-testid={`mrank-profile-key-${row.profile.id}`}
                      >
                        <Lock size={11} />
                        <span>
                          {row.status === 'retired'
                            ? t('settings.models.profiles.retiredKey')
                            : row.maskedKey || t('settings.models.profiles.missingKey')}
                        </span>
                      </span>
                    </td>
                    <td data-label={t('settings.models.profiles.colProtocol')}>
                      <div className="mrank-chip-group">
                        {row.protocols.length > 0 ? (
                          row.protocols.map((p) => (
                            <span key={p} className="s-kind">
                              {p}
                            </span>
                          ))
                        ) : (
                          <span className="mrank-dim-dash">—</span>
                        )}
                      </div>
                    </td>
                    <td data-label={t('settings.models.profiles.colStatus')}>
                      {row.status === 'retired' ? (
                        <span className="mrank-avail is-warn">
                          <AlertTriangle size={11} />
                          <span>{t('settings.models.profiles.statusRetired')}</span>
                        </span>
                      ) : row.status === 'no_key' ? (
                        <span className="mrank-avail is-warn">
                          <span className="mrank-dot-warn" aria-hidden="true" />
                          <span>{t('settings.models.profiles.statusNoKey')}</span>
                        </span>
                      ) : row.status === 'ok' ? (
                        <span className="mrank-avail">
                          <span className="mrank-dot-ok" aria-hidden="true" />
                          <span>
                            {row.bestTtftMs !== null
                              ? t('settings.models.profiles.statusReadyLatency', {
                                  latency: formatLatencyMs(row.bestTtftMs),
                                })
                              : t('settings.models.profiles.statusReady')}
                          </span>
                        </span>
                      ) : (
                        <span className="mrank-avail">
                          <span className="mrank-dot-muted" aria-hidden="true" />
                          <span>{t('settings.models.profiles.statusUntested')}</span>
                        </span>
                      )}
                    </td>
                    <td data-label={t('settings.models.profiles.colRoles')}>
                      <div className="mrank-chip-group">
                        {row.status === 'retired' ? (
                          <span className="mrank-role-chip is-idle">
                            {t('settings.models.profiles.notRanked')}
                          </span>
                        ) : (
                          <>
                            {row.rankedCount > 0 && (
                              <span className="mrank-role-chip">
                                {t('settings.models.profiles.modelCountChip', {
                                  count: row.rankedCount,
                                })}
                              </span>
                            )}
                            {row.roles.map((r) => (
                              <span key={r} className="mrank-role-chip">
                                {r}
                              </span>
                            ))}
                            {row.rankedCount === 0 && row.roles.length === 0 && (
                              <span className="mrank-role-chip is-idle">
                                {t('settings.models.profiles.notRanked')}
                              </span>
                            )}
                          </>
                        )}
                      </div>
                    </td>
                  </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}
      </div>
    </section>
  );
}
