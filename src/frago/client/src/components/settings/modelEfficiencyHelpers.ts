/**
 * Pure presentation/formatting helpers for Settings ▸ Models & Efficiency.
 * Keep sorting, filtering, and command construction deterministic and testable.
 */

import type {
  HarnessSubscriptionItem,
  ModelRankingItem,
  ModelRankingRecommendations,
  ProfileItem,
} from '@/types/api';
import {
  sanitizeDiagnosticText,
  sanitizeMaskedApiKey,
} from '@/ontology/readonlyProjection';

export type RankingSourceFilter = 'all' | 'official' | 'profile';
export type RankingSortBy = 'efficiency' | 'capability' | 'speed';

export type DispatchSlotKey =
  | 'strongest_reasoning'
  | 'best_efficiency'
  | 'fastest_lookup'
  | 'long_context';

export function isOfficialSourceKind(sourceKind: string): boolean {
  return sourceKind === 'official_subscription' || sourceKind === 'official_free';
}

export function filterRankingItems(
  items: readonly ModelRankingItem[],
  sourceFilter: RankingSourceFilter,
): ModelRankingItem[] {
  if (sourceFilter === 'all') return [...items];
  if (sourceFilter === 'official') {
    return items.filter((item) => isOfficialSourceKind(item.source_kind));
  }
  return items.filter((item) => item.source_kind === 'profile_api');
}

export function sortRankingItems(
  items: readonly ModelRankingItem[],
  sortBy: RankingSortBy,
): ModelRankingItem[] {
  const num = (v: number | null | undefined): number =>
    typeof v === 'number' && Number.isFinite(v) ? v : -1;

  return [...items].sort((a, b) => {
    if (sortBy === 'capability') {
      const diff = num(b.capability_score) - num(a.capability_score);
      if (diff !== 0) return diff;
      return num(b.efficiency_score) - num(a.efficiency_score);
    }
    if (sortBy === 'speed') {
      const diff = num(b.speed_score) - num(a.speed_score);
      if (diff !== 0) return diff;
      const tpsDiff = num(b.tps) - num(a.tps);
      if (tpsDiff !== 0) return tpsDiff;
      return num(b.efficiency_score) - num(a.efficiency_score);
    }
    // default: efficiency
    const diff = num(b.efficiency_score) - num(a.efficiency_score);
    if (diff !== 0) return diff;
    return (a.rank || 999) - (b.rank || 999);
  });
}

export function formatRankIndex(indexZeroBased: number): string {
  return String(indexZeroBased + 1).padStart(2, '0');
}

export function formatIntegerScore(score: number | null | undefined): string {
  if (typeof score !== 'number' || !Number.isFinite(score)) return '—';
  return String(Math.round(score));
}

export function formatEfficiencyScore(score: number | null | undefined): string {
  if (typeof score !== 'number' || !Number.isFinite(score)) return '—';
  return score.toFixed(1);
}

export function formatTps(tps: number | null | undefined): string {
  if (typeof tps !== 'number' || !Number.isFinite(tps) || tps <= 0) return '—';
  return `${Math.round(tps)} tok/s`;
}

export function formatTtft(ttftMs: number | null | undefined): string {
  if (typeof ttftMs !== 'number' || !Number.isFinite(ttftMs) || ttftMs <= 0) return '—';
  if (ttftMs < 1000) {
    return `TTFT ${(ttftMs / 1000).toFixed(2)} s`;
  }
  return `TTFT ${(ttftMs / 1000).toFixed(2)} s`;
}

export function formatLatencyMs(ms: number | null | undefined): string {
  if (typeof ms !== 'number' || !Number.isFinite(ms) || ms < 0) return '—';
  return `${Math.round(ms)} ms`;
}

export function formatShortTimestamp(iso: string | null | undefined): string {
  if (!iso) return '—';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  const hh = String(d.getHours()).padStart(2, '0');
  const mm = String(d.getMinutes()).padStart(2, '0');
  const now = new Date();
  const sameDay =
    d.getFullYear() === now.getFullYear() &&
    d.getMonth() === now.getMonth() &&
    d.getDate() === now.getDate();
  if (sameDay) {
    return `${hh}:${mm}`;
  }
  const month = String(d.getMonth() + 1).padStart(2, '0');
  const day = String(d.getDate()).padStart(2, '0');
  return `${month}-${day} ${hh}:${mm}`;
}

export function buildCloneCommand(item: ModelRankingItem): string {
  if (item.clone_command && item.clone_command.trim()) {
    return sanitizeDiagnosticText(item.clone_command, 200);
  }
  const harness = item.primary_harness || item.compatible_harnesses?.[0] || 'coreagent';
  if (isOfficialSourceKind(item.source_kind)) {
    return `frago employee clone --harness ${harness} --profile official --model ${item.model_id}`;
  }
  const profileRef = item.profile_id || 'default';
  return `frago employee clone --harness ${harness} --profile ${profileRef} --model ${item.model_id}`;
}

export interface FourDimItem {
  key: 'coding_reasoning' | 'tool_use' | 'long_context' | 'latency_stability';
  score: number | null;
}

export function extractFourDimensions(item: ModelRankingItem): FourDimItem[] {
  const bd = item.capability_breakdown;
  const pick = (v: number | null | undefined): number | null =>
    typeof v === 'number' && Number.isFinite(v) ? Math.round(v) : null;

  return [
    { key: 'coding_reasoning', score: pick(bd?.coding_reasoning) },
    { key: 'tool_use', score: pick(bd?.tool_use) },
    { key: 'long_context', score: pick(bd?.long_context) },
    { key: 'latency_stability', score: pick(bd?.latency_stability) },
  ];
}

export function primaryTierCode(item: ModelRankingItem): 'T1' | 'T2' | 'T3' | 'T4' {
  const first = item.recommended_tiers?.[0];
  if (first === 'T1' || first === 'T2' || first === 'T3' || first === 'T4') {
    return first;
  }
  if ((item.capability_score ?? 0) >= 94) return 'T3';
  if ((item.speed_score ?? 0) >= 92) return 'T1';
  if ((item.context_window ?? 0) >= 200_000) return 'T4';
  return 'T2';
}

export function resolveDispatchRecommendation(
  slot: DispatchSlotKey,
  recommendations: ModelRankingRecommendations | null | undefined,
  readyItems: readonly ModelRankingItem[],
): ModelRankingItem | null {
  if (readyItems.length === 0) return null;
  const targetKey = recommendations?.[slot];
  if (targetKey) {
    const found = readyItems.find((item) => item.candidate_key === targetKey);
    if (found) return found;
  }
  // Safe fallback strictly within readyItems (never pulls unsubscribed items!)
  if (slot === 'strongest_reasoning') {
    return sortRankingItems(readyItems, 'capability')[0] ?? null;
  }
  if (slot === 'fastest_lookup') {
    return sortRankingItems(readyItems, 'speed')[0] ?? null;
  }
  if (slot === 'long_context') {
    const withLongCtx = readyItems.filter((it) => (it.context_window ?? 0) >= 200_000);
    if (withLongCtx.length > 0) {
      return sortRankingItems(withLongCtx, 'efficiency')[0] ?? null;
    }
    return sortRankingItems(readyItems, 'efficiency')[0] ?? null;
  }
  return sortRankingItems(readyItems, 'efficiency')[0] ?? null;
}

export function formatProbeReceiptSummary(item: HarnessSubscriptionItem): string {
  const parts: string[] = [];
  if (typeof item.probe_exit_code === 'number') {
    parts.push(`exit ${item.probe_exit_code}`);
  }
  if (item.account_summary) {
    parts.push(sanitizeDiagnosticText(item.account_summary, 90));
  } else if (item.diagnostic_note) {
    parts.push(sanitizeDiagnosticText(item.diagnostic_note, 90));
  }
  return parts.join(' · ');
}

export function buildExpandedProbeReceipt(item: HarnessSubscriptionItem): string {
  if (item.probe_output_preview && item.probe_output_preview.trim()) {
    return sanitizeDiagnosticText(item.probe_output_preview, 600);
  }
  const lines: string[] = [];
  if (item.probe_command) {
    lines.push(`$ ${item.probe_command}`);
  }
  const payload: Record<string, unknown> = {
    subscription_status: item.subscription_status,
    has_official_subscription: item.has_official_subscription,
    binding_mode: item.binding_mode,
  };
  if (typeof item.probe_exit_code === 'number') {
    payload.exit_code = item.probe_exit_code;
  }
  if (typeof item.probe_latency_ms === 'number') {
    payload.latency_ms = Math.round(item.probe_latency_ms);
  }
  if (typeof item.official_models_count === 'number' && item.official_models_count > 0) {
    payload.official_models_count = item.official_models_count;
  }
  if (item.quota_groups && item.quota_groups.length > 0) {
    payload.quota_groups = item.quota_groups.map((g) => ({
      group: g.group_name,
      weekly_remaining_pct: g.weekly_remaining_pct ?? null,
      short_window_remaining_pct: g.short_window_remaining_pct ?? null,
    }));
  }
  if (item.diagnostic_note) {
    payload.note = sanitizeDiagnosticText(item.diagnostic_note, 200);
  }
  lines.push(JSON.stringify(payload, null, 2));
  return lines.join('\n');
}

export function getProfileSafeMaskedKey(profile: ProfileItem): string {
  if (profile.kind === 'workbuddy') return '';
  return sanitizeMaskedApiKey(profile.api_key_masked).masked;
}
