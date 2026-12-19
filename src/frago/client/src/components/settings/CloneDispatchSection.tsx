/**
 * Zone D — Employee Clone Dispatch Efficiency Reference (2×2 four-tier cards).
 * Clicking any card highlights and expands the matching model in Zone B.
 */

import { useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Check, Copy, Layers } from 'lucide-react';
import type { ModelRankingItem, ModelRankingRecommendations } from '@/types/api';
import {
  buildCloneCommand,
  formatEfficiencyScore,
  formatIntegerScore,
  formatTps,
  isOfficialSourceKind,
  resolveDispatchRecommendation,
  type DispatchSlotKey,
} from './modelEfficiencyHelpers';

interface CloneDispatchSectionProps {
  recommendations: ModelRankingRecommendations | null | undefined;
  readyItems: ModelRankingItem[];
  highlightedKey: string | null;
  onSelectCandidate: (candidateKey: string) => void;
}

const DISPATCH_SLOTS: ReadonlyArray<{
  slot: DispatchSlotKey;
  tierKey: 'tierS' | 'tierA' | 'tierAPlus' | 'tierB';
}> = [
  { slot: 'strongest_reasoning', tierKey: 'tierS' },
  { slot: 'best_efficiency', tierKey: 'tierA' },
  { slot: 'fastest_lookup', tierKey: 'tierAPlus' },
  { slot: 'long_context', tierKey: 'tierB' },
];

export default function CloneDispatchSection({
  recommendations,
  readyItems,
  highlightedKey,
  onSelectCandidate,
}: CloneDispatchSectionProps) {
  const { t } = useTranslation();
  const [copiedSlot, setCopiedSlot] = useState<string | null>(null);

  const handleCopy = (slot: string, cmd: string) => {
    if (typeof navigator !== 'undefined' && navigator.clipboard?.writeText) {
      void navigator.clipboard.writeText(cmd).catch(() => {});
    }
    setCopiedSlot(slot);
    setTimeout(() => {
      setCopiedSlot((prev) => (prev === slot ? null : prev));
    }, 1800);
  };

  return (
    <section className="mrank-card" data-testid="mrank-zone-dispatch">
      <div className="mrank-card-hd">
        <div>
          <h3>
            <Layers size={14} strokeWidth={1.7} />
            <span>{t('settings.models.dispatch.title')}</span>
          </h3>
          <p className="mrank-card-sub">{t('settings.models.dispatch.subtitle')}</p>
        </div>
      </div>

      <div className="mrank-card-bd">
        <div className="mrank-sgrid">
          {DISPATCH_SLOTS.map(({ slot, tierKey }) => {
            const item = resolveDispatchRecommendation(slot, recommendations, readyItems);
            const isActive = Boolean(item && highlightedKey === item.candidate_key);
            const isOfficial = item ? isOfficialSourceKind(item.source_kind) : false;
            const cmd = item ? buildCloneCommand(item) : '';

            return (
              <div
                key={slot}
                role={item ? 'button' : undefined}
                tabIndex={item ? 0 : undefined}
                data-testid={`mrank-dispatch-card-${slot}`}
                className={`mrank-scard${isActive ? ' is-active' : ''}${!item ? ' is-empty' : ''}`}
                onClick={() => {
                  if (item) onSelectCandidate(item.candidate_key);
                }}
                onKeyDown={(e) => {
                  if (item && (e.key === 'Enter' || e.key === ' ')) {
                    e.preventDefault();
                    onSelectCandidate(item.candidate_key);
                  }
                }}
              >
                <div className="mrank-scard-hd">
                  <span className="mrank-scard-ttl">
                    {t(`settings.models.dispatch.slots.${slot}.title`)}
                  </span>
                  <span className="mrank-scard-tier">
                    {t(`settings.models.dispatch.tiers.${tierKey}`)}
                  </span>
                </div>

                {item ? (
                  <>
                    <div className="mrank-scard-rec">
                      <span className="mrank-scard-model" title={item.model_id}>
                        {item.model_id}
                      </span>
                      <span
                        className={`mrank-src-pill ${isOfficial ? 'is-official' : 'is-api'}`}
                      >
                        {isOfficial
                          ? `${t('settings.models.binding.official')} · ${item.primary_harness || ''}`
                          : `Profile API · ${item.profile_name || item.source_label || ''}`}
                      </span>
                    </div>

                    <div className="mrank-scard-stats">
                      <span>
                        {t('settings.models.dispatch.statCap')}{' '}
                        <b>{formatIntegerScore(item.capability_score)}</b>
                      </span>
                      <span>
                        {t('settings.models.dispatch.statSpeed')}{' '}
                        <b>{formatTps(item.tps)}</b>
                      </span>
                      <span>
                        {t('settings.models.dispatch.statEff')}{' '}
                        <b>{formatEfficiencyScore(item.efficiency_score)}</b>
                      </span>
                    </div>

                    <p className="mrank-scard-why">
                      {t(`settings.models.dispatch.slots.${slot}.why`)}
                    </p>

                    <div className="mrank-scard-cmd-row">
                      <code className="mrank-scard-cmd">$ {cmd}</code>
                      <button
                        type="button"
                        className="mrank-copy-btn"
                        aria-label={t('settings.models.copy')}
                        onClick={(e) => {
                          e.stopPropagation();
                          handleCopy(slot, cmd);
                        }}
                      >
                        {copiedSlot === slot ? <Check size={11} /> : <Copy size={11} />}
                      </button>
                    </div>
                  </>
                ) : (
                  <p className="mrank-scard-empty-txt">
                    {t('settings.models.dispatch.noModelAvailable')}
                  </p>
                )}
              </div>
            );
          })}
        </div>
      </div>
    </section>
  );
}
