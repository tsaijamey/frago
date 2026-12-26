/**
 * 外部消息通道换代与前序抽屉展示映射工具（位于 L1 展示边界，负责受控枚举到双语白话文案映射）。
 * 严禁把 `context_watermark` / `hard_steps` / `hard_context_tokens` 等内部工程枚举裸露给用户。
 */

import type { TFunction } from 'i18next';
import {
  normalizeChannelRolloverKind,
  normalizeChannelRolloverReason,
  type ChannelRolloverKind,
} from '@/ontology/runtime';

const REASON_I18N_KEY_MAP: Record<string, string> = {
  hard_steps: 'workbench.rail.rolloverReasonHardSteps',
  soft_steps: 'workbench.rail.rolloverReasonSoftSteps',
  context_watermark: 'workbench.rail.rolloverReasonContextWatermark',
  hard_context_tokens: 'workbench.rail.rolloverReasonContextTokens',
  idle_boundary: 'workbench.rail.rolloverReasonIdleBoundary',
  manual_handoff: 'workbench.rail.rolloverReasonManualHandoff',
  manual_new: 'workbench.rail.rolloverReasonManualNew',
  new: 'workbench.rail.rolloverReasonManualNew',
};

export function formatRolloverReasonText(
  t: TFunction,
  kind?: ChannelRolloverKind | string | null,
  reason?: string | null
): string | null {
  const normReason = normalizeChannelRolloverReason(reason);
  if (normReason && REASON_I18N_KEY_MAP[normReason]) {
    return t(REASON_I18N_KEY_MAP[normReason]);
  }
  const normKind = normalizeChannelRolloverKind(kind);
  if (normKind === 'manual_new') {
    return t('workbench.rail.rolloverReasonManualNew');
  }
  if (normKind === 'manual_handoff') {
    return t('workbench.rail.rolloverReasonManualHandoff');
  }
  if (normKind === 'auto') {
    return t('workbench.rail.rolloverReasonAutoDefault');
  }
  return null;
}

export function formatChannelGenerationHint(
  t: TFunction,
  generation: number | null | undefined,
  kind?: ChannelRolloverKind | string | null,
  reason?: string | null
): string {
  const reasonText = formatRolloverReasonText(t, kind, reason);
  if (generation && generation > 0) {
    if (reasonText) {
      return t('workbench.rail.channelGenTooltipWithReason', {
        n: generation,
        reason: reasonText,
      });
    }
    return t('workbench.rail.channelGenTooltip', { n: generation });
  }
  return reasonText ?? t('workbench.rail.channelSectionTitle');
}
