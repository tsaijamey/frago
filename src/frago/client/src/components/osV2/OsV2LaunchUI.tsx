/**
 * OsV2LaunchUI — Frago OS 2.0 启动准备期与跨页提醒视图组件集（PM-RELEASE-20261221-OS2-LAUNCH-AND-ABORT-FE-1）。
 *
 * 严格对齐视觉定稿与唯一主原型：
 * 1. `OsV2LaunchPlaceholderCard`：L2 运转中列顶部多槽位启动占位卡（3 步条、实时计时、活体保活提示、失败原位保留草稿「放弃 / 编辑重发」）；
 * 2. `OsV2CrossLaunchBanner`：切离原页时的 1320px 齐边三态高对比跨页提醒条（准备中 / 已就绪不强跳 / 启动失败）；
 * 3. `OsV2L3WarmingCard`：L3 预热空窗期流内翠绿光轨预热卡（与顶栏、输入区五处同频）。
 */

import { useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { AlertTriangle, ChevronRight, ShieldCheck, X } from 'lucide-react';
import type { EmployeePost } from '@/hooks/useEmployees';
import type { SessionLaunch } from '@/hooks/useSessionLaunch';
import { projectLaunchStepStates, type LaunchStepVisualState } from '@/ontology/runtime';
import EmployeeAvatar from '@/components/employees/EmployeeAvatar';
import {
  computeLaunchElapsedMs,
  extractLaunchPromptPreview,
  formatLaunchClock,
  formatLaunchShortCwd,
  resolveCrossBannerStagePill,
  resolveEffectiveLaunchStage,
  resolveLaunchFailureDescription,
  resolveLaunchStageText,
} from '@/utils/launchCopy';

function useLiveClock(active: boolean): number {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    if (!active) return;
    setNow(Date.now());
    const id = setInterval(() => setNow(Date.now()), 1_000);
    return () => clearInterval(id);
  }, [active]);
  return now;
}

function StepBadge({
  stepNumber,
  state,
  label,
}: {
  stepNumber: 1 | 2 | 3;
  state: LaunchStepVisualState;
  label: string;
}) {
  const cls =
    state === 'done'
      ? 'is-done'
      : state === 'active'
        ? 'is-active'
        : state === 'failed'
          ? 'is-fail'
          : '';
  return (
    <span className={`v2-lstep ${cls}`} data-testid={`v2-launch-step-${stepNumber}`} data-step-state={state}>
      <span className="v2-lstep-dot" aria-hidden="true">
        {state === 'done' ? '✓' : state === 'failed' ? '×' : state === 'active' ? '' : stepNumber}
      </span>
      <span>{label}</span>
    </span>
  );
}

export function OsV2LaunchStepsBar({ launch }: { launch: SessionLaunch }) {
  const { t } = useTranslation();
  const stage = resolveEffectiveLaunchStage(launch);
  const steps = projectLaunchStepStates(
    stage,
    launch.lastNonFailedStage,
    launch.errorCode
  );
  return (
    <div className="v2-launch-steps" aria-label={t('osV2.launch.stepsAria')} data-testid="v2-launch-steps">
      <StepBadge stepNumber={1} state={steps.step1} label={t('osV2.launch.step1')} />
      <span
        className={`v2-lstep-line ${steps.line12 === 'done' ? 'is-done' : steps.line12 === 'failed' ? 'is-fail' : ''}`}
        aria-hidden="true"
      />
      <StepBadge stepNumber={2} state={steps.step2} label={t('osV2.launch.step2')} />
      <span
        className={`v2-lstep-line ${steps.line23 === 'done' ? 'is-done' : steps.line23 === 'failed' ? 'is-fail' : ''}`}
        aria-hidden="true"
      />
      <StepBadge stepNumber={3} state={steps.step3} label={t('osV2.launch.step3')} />
    </div>
  );
}

export interface OsV2LaunchPlaceholderCardProps {
  launch: SessionLaunch;
  onOpenSession: (sessionId: string, launch: SessionLaunch) => void;
  onEditRetry: (launch: SessionLaunch) => void;
  onDismiss: (handle: string) => void;
}

export function OsV2LaunchPlaceholderCard({
  launch,
  onOpenSession,
  onEditRetry,
  onDismiss,
}: OsV2LaunchPlaceholderCardProps) {
  const { t, i18n } = useTranslation();
  const isFailed = launch.phase === 'failed' || launch.stage === 'failed';
  const isReady = !isFailed && (launch.stage === 'ready' || Boolean(launch.sessionId));
  const now = useLiveClock(!isFailed && !isReady);

  const elapsedMs = computeLaunchElapsedMs(launch, now);
  const clockText = formatLaunchClock(elapsedMs);
  const stageText = resolveLaunchStageText(launch, t, i18n.language);
  const promptPreview = extractLaunchPromptPreview(launch.text, 140) || t('osV2.launch.emptyPrompt');
  const shortCwd = formatLaunchShortCwd(launch.cwd);
  const failureInfo = isFailed ? resolveLaunchFailureDescription(launch, t) : null;

  return (
    <div
      className={`v2-launch-card ${isFailed ? 'is-failed' : ''} ${isReady ? 'is-ready' : ''}`}
      data-testid={`v2-l2-launch-card-${launch.handle}`}
      data-launch-stage={launch.stage}
      data-launch-phase={launch.phase}
      role={isFailed ? 'alert' : 'status'}
    >
      {!isFailed && !isReady ? <div className="v2-xlaunch-rail" aria-hidden="true" /> : null}

      <div className="v2-launch-top">
        <span className={`v2-launch-status ${isFailed ? 'is-danger' : 'is-green'}`}>
          {isFailed ? (
            <AlertTriangle size={14} strokeWidth={2.1} aria-hidden="true" />
          ) : isReady ? (
            <span className="v2-dot green" aria-hidden="true" />
          ) : (
            <span className="v2-spinner is-sm" aria-hidden="true" />
          )}
          <span data-testid="v2-launch-card-stage-label">
            {isFailed
              ? t('osV2.launch.cardFailedTag')
              : isReady
                ? t('osV2.launch.cardReadyTag')
                : t('osV2.launch.cardLaunchingTag', { stage: stageText })}
          </span>
        </span>
        <span
          className={`v2-launch-clock ${isFailed ? 'is-danger' : ''}`}
          data-testid="v2-launch-card-clock"
        >
          {clockText}
        </span>
      </div>

      <div className="v2-launch-prompt" title={promptPreview} data-testid="v2-launch-card-prompt">
        {promptPreview}
      </div>

      <OsV2LaunchStepsBar launch={launch} />

      {!isFailed && !isReady && launch.livenessGuardActive ? (
        <div className="v2-launch-liveness" data-testid="v2-launch-liveness-guard">
          <ShieldCheck size={14} strokeWidth={2} aria-hidden="true" />
          <span>{t('osV2.launch.livenessGuardHint')}</span>
        </div>
      ) : null}

      {isFailed && failureInfo ? (
        <div className="v2-launch-reason" data-testid="v2-launch-card-error">
          <div>{failureInfo.reason}</div>
          {failureInfo.hint ? (
            <div className="v2-launch-reason-hint">{failureInfo.hint}</div>
          ) : null}
        </div>
      ) : null}

      <div className="v2-launch-ft">
        <span className="v2-launch-meta" title={launch.cwd}>
          {[launch.agentName, shortCwd].filter(Boolean).join(' · ')}
        </span>

        {isFailed ? (
          <div className="v2-launch-acts">
            <button
              type="button"
              className="v2-btn sm"
              data-testid={`v2-launch-discard-${launch.handle}`}
              onClick={() => onDismiss(launch.handle)}
            >
              {t('workbench.launch.dismiss')}
            </button>
            <button
              type="button"
              className="v2-abort-btn primary sm"
              data-testid={`v2-launch-retry-${launch.handle}`}
              onClick={() => onEditRetry(launch)}
            >
              {t('workbench.launch.backToEdit')}
            </button>
          </div>
        ) : isReady && launch.sessionId ? (
          <button
            type="button"
            className="v2-launch-open-link"
            data-testid={`v2-launch-open-${launch.handle}`}
            onClick={() => onOpenSession(launch.sessionId!, launch)}
          >
            <span>{t('osV2.launch.openSession')}</span>
            <ChevronRight size={13} strokeWidth={2} />
          </button>
        ) : null}
      </div>
    </div>
  );
}

export interface OsV2CrossLaunchBannerProps {
  launches: SessionLaunch[];
  employeeById: Map<string, EmployeePost>;
  onWatchProgress: (launch: SessionLaunch) => void;
  onEnterReadySession: (launch: SessionLaunch) => void;
  onReviewFailed: (launch: SessionLaunch) => void;
  onDismissBanner: (handle: string) => void;
}

/**
 * 切离目标员工页时在顶栏下方展示的 1320px 齐边高对比三态跨页提醒条。
 * 优先级：failed > ready > 最新进行中；并发存在其他跨页槽位时右侧展示聚合徽标。
 */
export function OsV2CrossLaunchBanner({
  launches,
  employeeById,
  onWatchProgress,
  onEnterReadySession,
  onReviewFailed,
  onDismissBanner,
}: OsV2CrossLaunchBannerProps) {
  const { t } = useTranslation();

  const sorted = [...launches].sort((a, b) => {
    const rank = (x: SessionLaunch) =>
      x.phase === 'failed' || x.stage === 'failed'
        ? 0
        : x.stage === 'ready' || Boolean(x.sessionId)
          ? 1
          : 2;
    const diff = rank(a) - rank(b);
    return diff !== 0 ? diff : b.at - a.at;
  });

  const primary = sorted[0] ?? null;
  const isFailed = Boolean(primary && (primary.phase === 'failed' || primary.stage === 'failed'));
  const isReady = Boolean(
    primary && !isFailed && (primary.stage === 'ready' || Boolean(primary.sessionId))
  );
  const now = useLiveClock(Boolean(primary && !isFailed && !isReady));

  if (!primary) return null;

  const emp = primary.employeeId ? employeeById.get(primary.employeeId) ?? null : null;
  const whoName =
    emp?.title || primary.employeeTitle || primary.agentName || t('osV2.l2.independentTitle');
  const stepInfo = projectLaunchStepStates(
    resolveEffectiveLaunchStage(primary),
    primary.lastNonFailedStage,
    primary.errorCode
  );
  const stagePill = resolveCrossBannerStagePill(primary, stepInfo.activeStepIndex, t);
  const promptTxt = extractLaunchPromptPreview(primary.text, 90);
  const elapsedTxt = formatLaunchClock(computeLaunchElapsedMs(primary, now));

  const others = sorted.slice(1);
  const otherReadyCount = others.filter(
    (x) => x.phase !== 'failed' && x.stage !== 'failed' && (x.stage === 'ready' || Boolean(x.sessionId))
  ).length;
  const otherFailedCount = others.filter(
    (x) => x.phase === 'failed' || x.stage === 'failed'
  ).length;
  const moreBadge =
    others.length === 0
      ? null
      : otherFailedCount > 0
        ? t('osV2.launch.crossMoreFailed', { n: otherFailedCount })
        : otherReadyCount > 0
          ? t('osV2.launch.crossMoreReady', { n: otherReadyCount })
          : t('osV2.launch.crossMoreActive', { n: others.length });

  const whoLabel = isFailed
    ? t('osV2.launch.crossFailedWho', { name: whoName })
    : isReady
      ? t('osV2.launch.crossReadyWho', { name: whoName })
      : t('osV2.launch.crossStartingWho', { name: whoName });

  return (
    <div
      className="v2-xlaunch-wrap"
      data-testid="v2-cross-launch-strip"
      data-launch-state={isFailed ? 'failed' : isReady ? 'ready' : 'launching'}
      data-launch-handle={primary.handle}
    >
      <div
        className={`v2-xlaunch-bar ${isFailed ? 'is-failed' : isReady ? 'is-ready' : ''}`}
        role={isFailed ? 'alert' : 'status'}
        data-testid="v2-launch-status-banner"
        data-launch-phase={primary.phase}
      >
        {!isFailed && !isReady ? <div className="v2-xlaunch-rail" aria-hidden="true" /> : null}

        <div className="v2-xlaunch-l">
          {isFailed ? (
            <AlertTriangle size={15} strokeWidth={2.1} className="v2-xlaunch-ico" aria-hidden="true" />
          ) : isReady ? (
            <span className="v2-dot green" style={{ width: 9, height: 9 }} aria-hidden="true" />
          ) : (
            <span className="v2-spinner" aria-hidden="true" />
          )}

          {emp ? (
            <EmployeeAvatar
              employeeId={emp.member_post_id}
              avatar={emp.avatar_resolved}
              size={22}
              ariaLabel={emp.title}
            />
          ) : null}

          <span className="v2-xlaunch-who">{whoLabel}</span>
          <span className="v2-xlaunch-stage" data-testid="v2-cross-launch-stage">
            {stagePill}
          </span>
          {promptTxt ? (
            <span className="v2-xlaunch-prompt" title={promptTxt}>
              “{promptTxt}”
            </span>
          ) : null}
        </div>

        <div className="v2-xlaunch-r">
          {!isFailed ? (
            <span className="v2-xlaunch-timer" data-testid="v2-cross-launch-timer">
              {elapsedTxt}
            </span>
          ) : null}

          {moreBadge ? (
            <span className="v2-xlaunch-more" data-testid="v2-cross-launch-more">
              {moreBadge}
            </span>
          ) : null}

          {isFailed ? (
            <button
              type="button"
              className="v2-xlaunch-cta is-danger"
              data-testid="v2-launch-retry-btn"
              onClick={() => onReviewFailed(primary)}
            >
              <span>{t('osV2.launch.crossCtaFailed')}</span>
            </button>
          ) : isReady ? (
            <button
              type="button"
              className="v2-xlaunch-cta is-solid"
              data-testid="v2-cross-launch-enter-btn"
              onClick={() => onEnterReadySession(primary)}
            >
              <span>{t('osV2.launch.crossCtaReady')}</span>
            </button>
          ) : (
            <button
              type="button"
              className="v2-xlaunch-cta"
              data-testid="v2-cross-launch-watch-btn"
              onClick={() => onWatchProgress(primary)}
            >
              <span>{t('osV2.launch.crossCtaWatch')}</span>
            </button>
          )}

          <button
            type="button"
            className="v2-xlaunch-close"
            data-testid="v2-launch-dismiss-btn"
            title={t('workbench.launch.dismiss')}
            aria-label={t('workbench.launch.dismiss')}
            onClick={() => onDismissBanner(primary.handle)}
          >
            <X size={13} strokeWidth={2} />
          </button>
        </div>
      </div>
    </div>
  );
}

export interface OsV2L3WarmingCardProps {
  launch: SessionLaunch;
}

export function OsV2L3WarmingCard({ launch }: OsV2L3WarmingCardProps) {
  const { t, i18n } = useTranslation();
  const now = useLiveClock(launch.phase !== 'failed');
  const elapsedTxt = formatLaunchClock(computeLaunchElapsedMs(launch, now));
  const promptPreview = extractLaunchPromptPreview(launch.text, 500);
  const stageText = resolveLaunchStageText(launch, t, i18n.language);

  return (
    <div className="v2-warm-stream" data-testid="v2-l3-warming-stream">
      {promptPreview ? (
        <div className="v2-warm-user-msg" data-testid="v2-l3-warming-prompt">
          <div className="v2-warm-user-meta">
            <strong>{t('osV2.launch.youLabel')}</strong>
            <span>{t('osV2.launch.justNow')}</span>
          </div>
          <div className="v2-warm-user-text">{promptPreview}</div>
        </div>
      ) : null}

      <div className="v2-warm-card" data-testid="v2-l3-warm-card">
        <div className="v2-xlaunch-rail" aria-hidden="true" />
        <div className="v2-launch-top">
          <span className="v2-launch-status is-green">
            <span className="v2-spinner is-sm" aria-hidden="true" />
            <span>
              {launch.sessionId
                ? t('osV2.launch.warmingClaimedTitle')
                : t('osV2.launch.cardLaunchingTag', { stage: stageText })}
            </span>
          </span>
          <span className="v2-launch-clock">{elapsedTxt}</span>
        </div>

        <OsV2LaunchStepsBar launch={launch} />

        {launch.livenessGuardActive ? (
          <div className="v2-launch-liveness" data-testid="v2-l3-warming-liveness">
            <ShieldCheck size={14} strokeWidth={2} aria-hidden="true" />
            <span>{t('osV2.launch.livenessGuardHint')}</span>
          </div>
        ) : (
          <div className="v2-warm-desc">{t('osV2.launch.warmingDesc')}</div>
        )}
      </div>
    </div>
  );
}
