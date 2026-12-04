/**
 * AutoUpdateRestartModal — 确认重启 Frago 服务宽浮窗（920px 统一骨架）。
 *
 * 严格遵循设计规格与主原型：
 * - 点击遮罩不关闭（防误触），仅允许通过右上角 ×、Esc 或底部按钮关闭；
 * - 打开时实时调用 GET /api/server/restart-impact 探测真实活跃任务；
 * - 场景 A（无阻断活跃任务 · 安心态）：双栏展示「可安心重启」与「不受影响的工作现场」，
 *   按钮为「稍后」+ 品牌绿「立即重启」；
 * - 场景 B（有阻断活跃任务 · 防呆提醒态）：左栏琥珀框列出会中断的任务清单与自动重连监听，
 *   右栏绿框明示 Agent 会话与虚拟桌面不受影响，默认推荐「稍后重启」+ 次级「仍要立即重启」；
 * - 特例（非守护模式 can_restart=false）：退化为终端手动重启提示。
 */

import { useEffect, useMemo, useState } from 'react';
import { createPortal } from 'react-dom';
import { useTranslation } from 'react-i18next';
import {
  AlertTriangle,
  ArrowRight,
  Check,
  Clock,
  Info,
  LayoutGrid,
  Loader2,
  Lock,
  Monitor,
  Shield,
  Terminal,
  Wrench,
  X,
  Zap,
} from 'lucide-react';
import { getRestartImpact, restartServer } from '@/api/client';
import { useDataStore } from '@/stores/dataStore';
import { useUIStore } from '@/stores/uiStore';
import type { RestartImpactResponse } from '@/types/api';
import { formatVersionTag, getAutoUpdatePreview } from './autoUpdatePreview';

function formatElapsed(seconds: number | null | undefined): string {
  if (seconds == null || !Number.isFinite(seconds) || seconds < 0) return '';
  const mins = Math.floor(seconds / 60);
  const secs = Math.floor(seconds % 60);
  return `${String(mins).padStart(2, '0')}:${String(secs).padStart(2, '0')}`;
}

export default function AutoUpdateRestartModal() {
  const { t } = useTranslation();
  const realStatus = useDataStore((s) => s.updateStatus);
  const versionInfo = useDataStore((s) => s.versionInfo);
  const storeOpen = useDataStore((s) => s.updateModalOpen);
  const setModalOpen = useDataStore((s) => s.setUpdateModalOpen);
  const setUpdateStatus = useDataStore((s) => s.setUpdateStatus);
  const setExpectedRestartVersion = useDataStore((s) => s.setExpectedRestartVersion);
  const setBannerDismissed = useDataStore((s) => s.setUpdateBannerDismissed);
  const showToast = useUIStore((s) => s.showToast);

  const preview = useMemo(() => getAutoUpdatePreview(), []);
  const [previewDismissed, setPreviewDismissed] = useState(false);

  const isOpen = storeOpen || (Boolean(preview?.openModal) && !previewDismissed);
  const status = preview?.status ?? realStatus;

  const [impact, setImpact] = useState<RestartImpactResponse | null>(
    preview ? preview.impact : null
  );
  const [loading, setLoading] = useState(false);
  const [submitting, setSubmitting] = useState(false);

  const handleClose = () => {
    if (submitting) return;
    setModalOpen(false);
    if (preview?.openModal) {
      setPreviewDismissed(true);
    }
  };

  useEffect(() => {
    if (!isOpen) return;
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape') handleClose();
    };
    document.addEventListener('keydown', onKeyDown);
    return () => document.removeEventListener('keydown', onKeyDown);
  }, [isOpen, submitting]);

  useEffect(() => {
    if (!isOpen) return;
    if (preview) {
      setImpact(preview.impact);
      setLoading(false);
      return;
    }

    let cancelled = false;
    setLoading(true);
    void getRestartImpact()
      .then((res) => {
        if (!cancelled) setImpact(res);
      })
      .catch(() => {
        if (!cancelled) {
          setImpact({
            can_restart: true,
            has_blocking_tasks: false,
            blocking_count: 0,
            running_recipes: [],
            active_schedules: [],
            active_upgrades: [],
            running_daemons: [],
            tmux_sessions_count: 0,
          });
        }
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });

    return () => {
      cancelled = true;
    };
  }, [isOpen, preview]);

  if (!isOpen) return null;

  const currentVer = formatVersionTag(
    status?.current_version || versionInfo?.current_version || '0.0.0'
  );
  const targetVer = formatVersionTag(
    status?.installed_version || status?.target_version || versionInfo?.latest_version || ''
  );

  const isBusy = Boolean(impact?.has_blocking_tasks);
  const canRestart = impact ? impact.can_restart : true;
  const modalKind = !canRestart ? 'manual' : isBusy ? 'busy' : 'safe';
  const tmuxCount = impact?.tmux_sessions_count ?? 0;

  const handleConfirmRestart = async () => {
    if (submitting) return;
    setSubmitting(true);

    if (preview) {
      setExpectedRestartVersion(targetVer);
      setUpdateStatus({
        ...(status || { status: 'restarting', progress: 100, message: '', error: null }),
        status: 'restarting',
        progress: 100,
      });
      setBannerDismissed(false);
      setModalOpen(false);
      setPreviewDismissed(true);
      setSubmitting(false);
      showToast(t('autoUpdate.modal.restartingToast', { version: targetVer }), 'info');
      return;
    }

    try {
      setExpectedRestartVersion(targetVer);
      setBannerDismissed(false);
      await restartServer();
      setUpdateStatus({
        ...(status || { status: 'restarting', progress: 100, message: '', error: null }),
        status: 'restarting',
        progress: 100,
      });
      setModalOpen(false);
      showToast(t('autoUpdate.modal.restartingToast', { version: targetVer }), 'info');
    } catch (err) {
      // 网络断开往往意味着服务已开始重启；仅当明确 409 非守护模式时提示用户
      const msg = err instanceof Error ? err.message : String(err);
      if (msg.includes('409') || msg.toLowerCase().includes('daemon')) {
        setExpectedRestartVersion(null);
        setImpact((prev) => (prev ? { ...prev, can_restart: false } : prev));
        showToast(t('autoUpdate.modal.manualRestartRequired'), 'warning');
      } else {
        setUpdateStatus({
          ...(status || { status: 'restarting', progress: 100, message: '', error: null }),
          status: 'restarting',
          progress: 100,
        });
        setModalOpen(false);
        showToast(t('autoUpdate.modal.restartingToast', { version: targetVer }), 'info');
      }
    } finally {
      setSubmitting(false);
    }
  };

  return createPortal(
    <div
      className="au-modal-backdrop"
      data-testid="au-restart-modal"
      data-modal-kind={modalKind}
    >
      <div
        className="au-modal-win"
        role="dialog"
        aria-modal="true"
        aria-labelledby="au-modal-title"
      >
        <div className="au-modal-head">
          <div className="au-modal-hd-l">
            <h3 id="au-modal-title">{t('autoUpdate.modal.title')}</h3>
            {loading ? (
              <span className="au-hd-pill">
                <Loader2 size={11} className="cs-spin" />
                <span>{t('autoUpdate.modal.probing')}</span>
              </span>
            ) : !canRestart ? (
              <span className="au-hd-pill is-warn">
                {t('autoUpdate.modal.pillManual')}
              </span>
            ) : isBusy ? (
              <span className="au-hd-pill is-warn">
                {t('autoUpdate.modal.pillBusy', { n: impact?.blocking_count ?? 0 })}
              </span>
            ) : (
              <span className="au-hd-pill is-ok">
                {t('autoUpdate.modal.pillSafe')}
              </span>
            )}
          </div>
          <button
            type="button"
            className="ui-icon-btn"
            aria-label={t('common.close')}
            onClick={handleClose}
            disabled={submitting}
          >
            <X size={16} />
          </button>
        </div>

        <div className="au-modal-body">
          {/* 版本跃迁条 */}
          <div className="au-ver-strip">
            <div className="au-ver-flow">
              <div className="au-ver-node">
                <span className="au-ver-k">{t('autoUpdate.modal.currentVersion')}</span>
                <span className="au-ver-v">{currentVer}</span>
              </div>
              <span className="au-ver-arrow">
                <ArrowRight size={14} />
              </span>
              <div className="au-ver-node">
                <span className="au-ver-k">{t('autoUpdate.modal.installedVersion')}</span>
                <span className="au-ver-v is-new">{targetVer}</span>
              </div>
            </div>
            <div className="au-ver-meta">
              <span>{t('autoUpdate.modal.verifiedNote')}</span>
              <span className="sep">·</span>
              <span>{t('autoUpdate.modal.etaNote')}</span>
            </div>
          </div>

          {!canRestart ? (
            <div className="au-panel is-warn">
              <div className="au-panel-h">
                <Terminal size={14} />
                <span>{t('autoUpdate.modal.manualTitle')}</span>
              </div>
              <div className="au-panel-desc">
                {t('autoUpdate.modal.manualDesc', { version: targetVer })}
              </div>
            </div>
          ) : isBusy && impact ? (
            <>
              <div className="au-grid is-busy">
                <div className="au-panel is-warn">
                  <div className="au-panel-h">
                    <AlertTriangle size={14} />
                    <span>{t('autoUpdate.modal.busyLeftTitle')}</span>
                  </div>
                  <div className="au-panel-desc">
                    {t('autoUpdate.modal.busyLeftDesc')}
                  </div>
                  <div className="au-list">
                    {impact.running_recipes.map((r) => {
                      const elapsed = formatElapsed(r.elapsed_seconds);
                      return (
                        <div key={`recipe-${r.id || r.name}`} className="au-item">
                          <span className="au-item-ico is-warn">
                            <LayoutGrid size={13} />
                          </span>
                          <div className="au-item-body">
                            <div className="au-item-top">
                              <span className="au-item-t">
                                {t('autoUpdate.modal.itemRecipePrefix')} ·{' '}
                                <code>{r.name}</code>
                              </span>
                              <span className="au-item-tag is-interrupt">
                                {t('autoUpdate.modal.tagInterrupt')}
                              </span>
                            </div>
                            <div className="au-item-sub">
                              {elapsed
                                ? t('autoUpdate.modal.itemRecipeSubWithElapsed', { elapsed })
                                : t('autoUpdate.modal.itemRecipeSub')}
                            </div>
                          </div>
                        </div>
                      );
                    })}

                    {impact.active_schedules.map((s) => (
                      <div key={`sched-${s.id}`} className="au-item">
                        <span className="au-item-ico is-warn">
                          <Clock size={13} />
                        </span>
                        <div className="au-item-body">
                          <div className="au-item-top">
                            <span className="au-item-t">
                              {t('autoUpdate.modal.itemSchedulePrefix')} · {s.name}
                            </span>
                            <span className="au-item-tag is-interrupt">
                              {t('autoUpdate.modal.tagInterrupt')}
                            </span>
                          </div>
                          <div className="au-item-sub">
                            {t('autoUpdate.modal.itemScheduleSub')}
                          </div>
                        </div>
                      </div>
                    ))}

                    {impact.active_upgrades.map((u) => (
                      <div key={`upg-${u.id}`} className="au-item">
                        <span className="au-item-ico is-warn">
                          <Wrench size={13} />
                        </span>
                        <div className="au-item-body">
                          <div className="au-item-top">
                            <span className="au-item-t">
                              {t('autoUpdate.modal.itemUpgradePrefix')} · <code>{u.name}</code>
                            </span>
                            <span className="au-item-tag is-interrupt">
                              {t('autoUpdate.modal.tagInterrupt')}
                            </span>
                          </div>
                          <div className="au-item-sub">
                            {t('autoUpdate.modal.itemUpgradeSub')}
                          </div>
                        </div>
                      </div>
                    ))}

                    {impact.running_daemons.map((d) => (
                      <div key={`daemon-${d.name}`} className="au-item">
                        <span className="au-item-ico">
                          <Zap size={13} />
                        </span>
                        <div className="au-item-body">
                          <div className="au-item-top">
                            <span className="au-item-t">
                              {t('autoUpdate.modal.itemDaemonPrefix')} · {d.name}
                            </span>
                            <span className="au-item-tag is-reconn">
                              {t('autoUpdate.modal.tagReconnect')}
                            </span>
                          </div>
                          <div className="au-item-sub">
                            {t('autoUpdate.modal.itemDaemonSub')}
                          </div>
                        </div>
                      </div>
                    ))}
                  </div>
                </div>

                <div className="au-panel is-safe">
                  <div className="au-panel-h">
                    <Shield size={14} />
                    <span>{t('autoUpdate.modal.exemptTitle')}</span>
                  </div>
                  <div className="au-panel-desc">
                    {t('autoUpdate.modal.exemptDesc')}
                  </div>
                  <div className="au-list">
                    <div className="au-item">
                      <span className="au-item-ico is-safe">
                        <Terminal size={13} />
                      </span>
                      <div className="au-item-body">
                        <div className="au-item-top">
                          <span className="au-item-t">
                            {t('autoUpdate.modal.exemptTmuxTitle')}
                          </span>
                          <span className="au-item-tag is-safe">
                            {t('autoUpdate.modal.tagUnaffected')}
                          </span>
                        </div>
                        <div className="au-item-sub">
                          {tmuxCount > 0
                            ? t('autoUpdate.modal.exemptTmuxSubCount', { n: tmuxCount })
                            : t('autoUpdate.modal.exemptTmuxSub')}
                        </div>
                      </div>
                    </div>
                    <div className="au-item">
                      <span className="au-item-ico is-safe">
                        <Monitor size={13} />
                      </span>
                      <div className="au-item-body">
                        <div className="au-item-top">
                          <span className="au-item-t">
                            {t('autoUpdate.modal.exemptDesktopTitle')}
                          </span>
                          <span className="au-item-tag is-safe">
                            {t('autoUpdate.modal.tagUnaffected')}
                          </span>
                        </div>
                        <div className="au-item-sub">
                          {t('autoUpdate.modal.exemptDesktopSub')}
                        </div>
                      </div>
                    </div>
                  </div>
                </div>
              </div>
              <div className="au-foot-note">
                <Info size={13} />
                <span>{t('autoUpdate.modal.busyFootNote')}</span>
              </div>
            </>
          ) : (
            <>
              <div className="au-grid">
                <div className="au-panel is-safe">
                  <div className="au-panel-h">
                    <Check size={14} />
                    <span>{t('autoUpdate.modal.safeLeftTitle')}</span>
                  </div>
                  <div className="au-panel-desc">
                    {t('autoUpdate.modal.safeLeftDesc')}
                  </div>
                  <div className="au-list">
                    <div className="au-item">
                      <span className="au-item-ico is-safe">
                        <LayoutGrid size={13} />
                      </span>
                      <div className="au-item-body">
                        <div className="au-item-top">
                          <span className="au-item-t">
                            {t('autoUpdate.modal.safeRecipesTitle')}
                          </span>
                          <span className="au-item-tag is-safe">
                            {t('autoUpdate.modal.zeroCount')}
                          </span>
                        </div>
                        <div className="au-item-sub">
                          {t('autoUpdate.modal.safeRecipesSub')}
                        </div>
                      </div>
                    </div>
                    <div className="au-item">
                      <span className="au-item-ico is-safe">
                        <Clock size={13} />
                      </span>
                      <div className="au-item-body">
                        <div className="au-item-top">
                          <span className="au-item-t">
                            {t('autoUpdate.modal.safeSchedulesTitle')}
                          </span>
                          <span className="au-item-tag is-safe">
                            {t('autoUpdate.modal.zeroCount')}
                          </span>
                        </div>
                        <div className="au-item-sub">
                          {t('autoUpdate.modal.safeSchedulesSub')}
                        </div>
                      </div>
                    </div>
                  </div>
                </div>

                <div className="au-panel">
                  <div className="au-panel-h">
                    <Shield size={14} />
                    <span>{t('autoUpdate.modal.safeRightTitle')}</span>
                  </div>
                  <div className="au-panel-desc">
                    {t('autoUpdate.modal.safeRightDesc')}
                  </div>
                  <div className="au-list">
                    <div className="au-item">
                      <span className="au-item-ico is-safe">
                        <Terminal size={13} />
                      </span>
                      <div className="au-item-body">
                        <div className="au-item-top">
                          <span className="au-item-t">
                            {t('autoUpdate.modal.safeTmuxTitle')}
                          </span>
                          <span className="au-item-tag is-safe">
                            {t('autoUpdate.modal.tagKeepRunning')}
                          </span>
                        </div>
                        <div className="au-item-sub">
                          {tmuxCount > 0
                            ? t('autoUpdate.modal.safeTmuxSubCount', { n: tmuxCount })
                            : t('autoUpdate.modal.safeTmuxSub')}
                        </div>
                      </div>
                    </div>
                    <div className="au-item">
                      <span className="au-item-ico is-safe">
                        <Monitor size={13} />
                      </span>
                      <div className="au-item-body">
                        <div className="au-item-top">
                          <span className="au-item-t">
                            {t('autoUpdate.modal.exemptDesktopTitle')}
                          </span>
                          <span className="au-item-tag is-safe">
                            {t('autoUpdate.modal.tagPreserved')}
                          </span>
                        </div>
                        <div className="au-item-sub">
                          {t('autoUpdate.modal.safeDesktopSub')}
                        </div>
                      </div>
                    </div>
                  </div>
                </div>
              </div>
              <div className="au-foot-note">
                <Info size={13} />
                <span>{t('autoUpdate.modal.safeFootNote', { version: targetVer })}</span>
              </div>
            </>
          )}
        </div>

        <div className="au-modal-foot">
          <span className="au-smf-hint">
            <Lock size={13} />
            <span>{t('autoUpdate.modal.backdropHint')}</span>
          </span>
          {!canRestart ? (
            <button
              type="button"
              className="au-btn au-btn--primary"
              data-testid="au-modal-got-it"
              onClick={handleClose}
            >
              {t('autoUpdate.modal.gotIt')}
            </button>
          ) : isBusy ? (
            <>
              <button
                type="button"
                className="au-btn au-btn--warn-out"
                data-testid="au-modal-force-restart"
                disabled={submitting || loading}
                onClick={() => void handleConfirmRestart()}
              >
                {t('autoUpdate.modal.forceRestart')}
              </button>
              <button
                type="button"
                className="au-btn au-btn--primary"
                data-testid="au-modal-later-primary"
                disabled={submitting}
                onClick={handleClose}
              >
                {t('autoUpdate.modal.laterRestart')}
              </button>
            </>
          ) : (
            <>
              <button
                type="button"
                className="au-btn"
                data-testid="au-modal-later"
                disabled={submitting}
                onClick={handleClose}
              >
                {t('autoUpdate.modal.later')}
              </button>
              <button
                type="button"
                className="au-btn au-btn--primary"
                data-testid="au-modal-confirm-restart"
                disabled={submitting || loading}
                onClick={() => void handleConfirmRestart()}
              >
                {submitting ? <Loader2 size={13} className="cs-spin" /> : null}
                <span>{t('autoUpdate.modal.restartNow')}</span>
              </button>
            </>
          )}
        </div>
      </div>
    </div>,
    document.body
  );
}
