/**
 * launchCopy — 展示边界专用双语大白话映射工具（严禁放在 ontology/ 或账本层）。
 *
 * 严格遵守后端权威契约：
 * - 仅根据服务端下发的 `stage`、`stageLabel`、`errorCode`、`livenessGuardActive`、`error` 做展示映射；
 * - 严禁重算 `stage` 或通过正则匹配 `error` 文本猜 `errorCode`；
 * - 格式化实时/定格计时（mm:ss）与首句纯文本预览（剥离系统语境块与引用标签）。
 */

import type { TFunction } from 'i18next';
import type { SessionLaunch } from '@/hooks/useSessionLaunch';
import type { SessionLaunchFailureCode, SessionLaunchStage } from '@/ontology/runtime';
import { splitEmployeeBlocks } from '@/utils/employeeBlocks';
import { splitSkillBlocks } from '@/utils/skillBlocks';
import { stripTextQuoteBlocks } from '@/utils/textQuoteBlocks';
import { parseWebBridgeContext } from '@/utils/webBridgeContext';

/** 格式化启动耗时为 mm:ss（等宽时钟展示，终态冻结）。 */
export function formatLaunchClock(elapsedMs: number): string {
  const totalSec = Math.max(0, Math.floor(elapsedMs / 1000));
  const mins = Math.floor(totalSec / 60);
  const secs = totalSec % 60;
  return `${String(mins).padStart(2, '0')}:${String(secs).padStart(2, '0')}`;
}

/** 计算当前应展示的耗时毫秒数：终态取冻结耗时，进行中按本地时钟平滑推进。 */
export function computeLaunchElapsedMs(launch: SessionLaunch, nowMs: number): number {
  const stage = resolveEffectiveLaunchStage(launch);
  const elapsedMs = launch.elapsedMs ?? 0;
  if (launch.phase === 'failed' || stage === 'ready') {
    if (elapsedMs > 0) return elapsedMs;
    if (typeof launch.resolvedAt === 'number') return Math.max(0, launch.resolvedAt - launch.at);
  }
  const localElapsed = Math.max(0, nowMs - launch.at);
  return Math.max(elapsedMs, localElapsed);
}

export function resolveEffectiveLaunchStage(
  launch: Pick<SessionLaunch, 'stage' | 'phase' | 'sessionId'>
): SessionLaunchStage {
  if (launch.stage) return launch.stage;
  if (launch.phase === 'failed') return 'failed';
  if (launch.sessionId || launch.phase === 'warming') return 'ready';
  return 'claiming';
}

/** 剥离内部员工语境块 / 技能块 / 引用标记，提取面向用户的干净首句摘要。 */
export function extractLaunchPromptPreview(rawText: string | null | undefined, maxLen = 120): string {
  if (!rawText) return '';
  const { text: afterEmp } = splitEmployeeBlocks(rawText);
  const { text: afterSkill } = splitSkillBlocks(afterEmp);
  const bridge = parseWebBridgeContext(afterSkill);
  const userPart = bridge.hasBridgeContext ? bridge.userPrompt : afterSkill;
  const cleaned = stripTextQuoteBlocks(userPart).replace(/\s+/g, ' ').trim();
  if (cleaned.length <= maxLen) return cleaned;
  return `${cleaned.slice(0, Math.max(1, maxLen - 1))}…`;
}

/** 把服务端阶段映射为可读标签（中文优先直采后端权威 stageLabel，英文走 i18n 词表）。 */
export function resolveLaunchStageText(
  launch: Pick<SessionLaunch, 'stage' | 'stageLabel' | 'phase' | 'sessionId'>,
  t: TFunction,
  language: string
): string {
  const isZh = language.toLowerCase().startsWith('zh');
  if (isZh && launch.stageLabel) {
    return launch.stageLabel;
  }
  const stage = resolveEffectiveLaunchStage(launch);
  const map: Record<SessionLaunchStage, string> = {
    launching: t('osV2.launch.stageLaunching'),
    submitting: t('osV2.launch.stageSubmitting'),
    claiming: t('osV2.launch.stageClaiming'),
    ready: t('osV2.launch.stageReady'),
    failed: t('osV2.launch.stageFailed'),
  };
  return map[stage] || launch.stageLabel || t('osV2.launch.stageLaunching');
}

/** 生成面向普通用户的失败说明（直接优先展示服务端已清洗文案，并用受控 17 码补充明确恢复指引）。 */
export function resolveLaunchFailureDescription(
  launch: Pick<SessionLaunch, 'error' | 'errorCode'>,
  t: TFunction
): { reason: string; hint: string } {
  const codeHintMap: Record<SessionLaunchFailureCode, string> = {
    claim_timeout: t('osV2.launch.codeHint.claim_timeout'),
    startup_not_ready: t('osV2.launch.codeHint.startup_not_ready'),
    startup_auth_required: t('osV2.launch.codeHint.startup_auth_required'),
    startup_trust_required: t('osV2.launch.codeHint.startup_trust_required'),
    submit_view_drifted: t('osV2.launch.codeHint.submit_view_drifted'),
    submit_unconfirmed: t('osV2.launch.codeHint.submit_unconfirmed'),
    terminal_busy: t('osV2.launch.codeHint.terminal_busy'),
    process_terminated_mid_turn: t('osV2.launch.codeHint.process_terminated_mid_turn'),
    upstream_stream_error: t('osV2.launch.codeHint.upstream_stream_error'),
    kernel_unavailable: t('osV2.launch.codeHint.kernel_unavailable'),
    launch_failed: t('osV2.launch.codeHint.launch_failed'),
    startup_onboarding_required: t('osV2.launch.codeHint.startup_onboarding_required'),
    startup_modal_blocked: t('osV2.launch.codeHint.startup_modal_blocked'),
    startup_single_writer_locked: t('osV2.launch.codeHint.startup_single_writer_locked'),
    startup_process_exited: t('osV2.launch.codeHint.startup_process_exited'),
    startup_session_missing: t('osV2.launch.codeHint.startup_session_missing'),
    startup_quota_or_billing_blocked: t('osV2.launch.codeHint.startup_quota_or_billing_blocked'),
  };

  const hint = launch.errorCode
    ? codeHintMap[launch.errorCode]
    : t('osV2.launch.draftPreservedHint');

  const reason = (launch.error || '').trim() || hint;
  return { reason, hint: reason === hint ? t('osV2.launch.draftPreservedHint') : hint };
}

/** 生成 3 步短标签，供跨页提醒条胶囊使用（如 `2/3 发送首句`）。 */
export function resolveCrossBannerStagePill(
  launch: Pick<SessionLaunch, 'stage' | 'phase' | 'sessionId' | 'livenessGuardActive' | 'lastNonFailedStage' | 'errorCode'>,
  stepIndex: 1 | 2 | 3,
  t: TFunction
): string {
  const stage = resolveEffectiveLaunchStage(launch);
  if (stage === 'failed') {
    return t('osV2.launch.crossStageFailed', { step: stepIndex });
  }
  if (stage === 'ready' || Boolean(launch.sessionId)) {
    return t('osV2.launch.crossStageReady');
  }
  if (launch.livenessGuardActive) {
    return t('osV2.launch.crossStageLiveness');
  }
  if (stage === 'launching') {
    return t('osV2.launch.crossStageStep1');
  }
  if (stage === 'submitting') {
    return t('osV2.launch.crossStageStep2');
  }
  return t('osV2.launch.crossStageStep3');
}

/** 精简目录路径展示（保留 ~/ 前缀或末尾两级）。 */
export function formatLaunchShortCwd(cwd: string | null | undefined): string {
  if (!cwd) return '';
  const trimmed = cwd.trim();
  const homeReplaced = trimmed.replace(/^\/Users\/[^/]+/, '~').replace(/^\/home\/[^/]+/, '~');
  if (homeReplaced.length <= 36) return homeReplaced;
  const parts = homeReplaced.split('/').filter(Boolean);
  if (parts.length <= 2) return homeReplaced;
  return `…/${parts.slice(-2).join('/')}`;
}
