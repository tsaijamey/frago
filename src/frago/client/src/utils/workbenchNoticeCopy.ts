/**
 * L1 展示边界文案映射（R3-C1 / R3-C2 / R3-C5）：
 * 将 L4 纯结构化裁决（NoticeArbitrationDecision）与错误码（IntentErrorCode）映射为
 * 既有 ComposerNotice 容器的双语大白话，严禁透出 HTTP 状态码、版本号、水标名或本体术语。
 */

import type { TFunction } from 'i18next';
import type { ComposerNotice } from '@/components/sessionWorkbench/Composer';
import type { IntentErrorCode, NoticeArbitrationDecision } from '@/ontology/runtime';

export function mapIntentErrorCodeToCopy(
  t: TFunction,
  errorCode: IntentErrorCode | null | undefined
): string {
  const key = errorCode ?? 'unknown_error';
  return t(`workbench.notice.errors.${key}`, {
    defaultValue: t('workbench.notice.errors.unknown_error'),
  });
}

export interface ComposeNoticeInput {
  decision: NoticeArbitrationDecision;
  branchNotice: ComposerNotice | null;
  t: TFunction;
  onCheckStalled?: () => void;
  onDismissFailed?: () => void;
  onRetryFailed?: () => void;
}

/**
 * 严格落实 R3-C1 槽位协同规则：
 * - 同一时刻最多渲染一条 ComposerNotice；
 * - P1 failed 与 P2 offline_reconciling 压过 branchNotice；
 * - P5 delivering 仅归既有发送信封容器，严禁占 ComposerNotice，亦不压过 branchNotice；
 * - P4 stalled_checkable 在点击「核对状态」期间防重入（onAction 置空并显示核对中）。
 */
export function resolveComposerNotice({
  decision,
  branchNotice,
  t,
  onCheckStalled,
  onDismissFailed,
  onRetryFailed,
}: ComposeNoticeInput): ComposerNotice | null {
  if (decision.state === 'failed') {
    return {
      text: mapIntentErrorCodeToCopy(t, decision.errorCode),
      tone: 'error',
      ...(onRetryFailed
        ? { actionLabel: t('workbench.notice.retryAction'), onAction: onRetryFailed }
        : {}),
      ...(onDismissFailed ? { onDismiss: onDismissFailed } : {}),
    };
  }

  if (decision.state === 'offline_reconciling') {
    return {
      text: t('workbench.notice.offlineReconciling'),
      tone: 'plain',
    };
  }

  // branchNotice（分支创建中 / 已就绪）优先于常规非阻断提示，且不被 P5 delivering 抢占
  if (branchNotice) {
    return branchNotice;
  }

  if (decision.state === 'decision_blocked') {
    return {
      text: t('workbench.notice.decisionBlocked'),
      tone: 'plain',
    };
  }

  if (decision.state === 'stalled_checkable') {
    return {
      text: decision.checkingStalled
        ? t('workbench.notice.stalledChecking')
        : t('workbench.notice.stalledCheckable'),
      tone: 'plain',
      ...(decision.checkingStalled
        ? { actionLabel: t('workbench.notice.checkingStatusAction') }
        : onCheckStalled
          ? { actionLabel: t('workbench.notice.checkStatusAction'), onAction: onCheckStalled }
          : {}),
    };
  }

  // P5 delivering & P6 idle：严禁在 ComposerNotice 中渲染（R3-C1）
  return null;
}
