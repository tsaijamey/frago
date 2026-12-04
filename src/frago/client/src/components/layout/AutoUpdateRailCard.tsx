/**
 * AutoUpdateRailCard — 左侧常驻导航栏底部的 PyPI 自动更新状态卡。
 *
 * 严格遵循设计规格：
 * - 日常空闲 / 本地 +local 构建 / 后台静默失败时完全隐藏（零视觉噪声）；
 * - 下载与安装中：展开态展示紧凑双行卡片与 3.5px 细进度条，收起态展示紧凑环形进度；
 * - 已就绪待重启：柔和品牌绿入口，点击弹出重启确认弹窗；
 * - 重启中：旋转图标提示预计 3–5 秒自动恢复。
 */

import { useMemo } from 'react';
import { useTranslation } from 'react-i18next';
import { ChevronRight, Download, RefreshCw } from 'lucide-react';
import { useDataStore } from '@/stores/dataStore';
import { formatVersionTag, getAutoUpdatePreview } from './autoUpdatePreview';

interface AutoUpdateRailCardProps {
  expanded: boolean;
}

export default function AutoUpdateRailCard({ expanded }: AutoUpdateRailCardProps) {
  const { t } = useTranslation();
  const realStatus = useDataStore((s) => s.updateStatus);
  const setUpdateModalOpen = useDataStore((s) => s.setUpdateModalOpen);

  const preview = useMemo(() => getAutoUpdatePreview(), []);
  const status = preview?.status ?? realStatus;

  if (!status) return null;

  // 本地构建静默屏蔽；静默失败不在侧栏打扰用户
  if (status.eligibility_reason === 'local_build') return null;
  if (status.status === 'idle' || status.status === 'completed') return null;
  if (status.status === 'error') return null;

  const isDownloading =
    status.status === 'downloading' ||
    status.status === 'installing' ||
    status.status === 'updating';
  const isReady = status.status === 'ready_to_restart';
  const isRestarting = status.status === 'restarting';

  if (!isDownloading && !isReady && !isRestarting) return null;

  const ver = formatVersionTag(status.installed_version || status.target_version);
  const pct = Math.min(100, Math.max(0, Math.round(status.progress || 0)));

  if (!expanded) {
    // 收起态：紧凑图标/环形进度，完整信息放 tooltip
    if (isDownloading) {
      const r = 10;
      const circumference = 2 * Math.PI * r;
      const dashOffset = circumference * (1 - pct / 100);
      const tooltip = t('autoUpdate.rail.downloadingTooltip', { version: ver, percent: pct });
      return (
        <div className="au-rail-slot au-rail-slot--collapsed">
          <div
            className="au-rail-ring"
            data-testid="au-rail-downloading"
            title={tooltip}
            aria-label={tooltip}
          >
            <svg width="26" height="26" viewBox="0 0 26 26" aria-hidden="true">
              <circle className="au-rail-ring-track" cx="13" cy="13" r={r} />
              <circle
                className="au-rail-ring-fill"
                cx="13"
                cy="13"
                r={r}
                strokeDasharray={circumference}
                strokeDashoffset={dashOffset}
              />
            </svg>
            <span className="au-rail-ring-ico">
              <Download size={11} strokeWidth={2} />
            </span>
          </div>
        </div>
      );
    }

    if (isReady) {
      const tooltip = t('autoUpdate.rail.readyTooltip', { version: ver });
      return (
        <div className="au-rail-slot au-rail-slot--collapsed">
          <button
            type="button"
            className="au-rail-compact-btn is-ready"
            data-testid="au-rail-ready"
            onClick={() => setUpdateModalOpen(true)}
            title={tooltip}
            aria-label={tooltip}
          >
            <span className="au-rail-dot" />
          </button>
        </div>
      );
    }

    const tooltip = t('autoUpdate.rail.restartingTitle', { version: ver });
    return (
      <div className="au-rail-slot au-rail-slot--collapsed">
        <div
          className="au-rail-compact-btn"
          data-testid="au-rail-restarting"
          title={tooltip}
          aria-label={tooltip}
        >
          <span className="au-rail-ico is-spin">
            <RefreshCw size={13} strokeWidth={1.75} />
          </span>
        </div>
      </div>
    );
  }

  // 展开态：严格对齐主原型双行紧凑卡片
  if (isDownloading) {
    const subText =
      status.status === 'installing'
        ? t('autoUpdate.rail.installingSub')
        : t('autoUpdate.rail.downloadingSub');
    const tooltip = t('autoUpdate.rail.downloadingTooltip', { version: ver, percent: pct });
    return (
      <div className="au-rail-slot">
        <div
          className="au-rail-card is-downloading"
          data-testid="au-rail-downloading"
          title={tooltip}
        >
          <div className="au-rail-top">
            <span className="au-rail-ico">
              <Download size={13} strokeWidth={1.75} />
            </span>
            <span className="au-rail-title">
              {t('autoUpdate.rail.updatingTitle', { version: ver })}
            </span>
            <span className="au-rail-pct">{pct}%</span>
          </div>
          <div className="au-rail-bar" role="progressbar" aria-valuenow={pct} aria-valuemin={0} aria-valuemax={100}>
            <i style={{ width: `${Math.max(pct, 2)}%` }} />
          </div>
          <div className="au-rail-sub">
            <span>{subText}</span>
          </div>
        </div>
      </div>
    );
  }

  if (isReady) {
    const tooltip = t('autoUpdate.rail.readyTooltip', { version: ver });
    return (
      <div className="au-rail-slot">
        <button
          type="button"
          className="au-rail-card is-ready"
          data-testid="au-rail-ready"
          title={tooltip}
          onClick={() => setUpdateModalOpen(true)}
        >
          <div className="au-rail-top">
            <span className="au-rail-dot" />
            <span className="au-rail-title">
              {t('autoUpdate.rail.readyTitle', { version: ver })}
            </span>
          </div>
          <div className="au-rail-sub">
            <span>{t('autoUpdate.rail.restartToApply')}</span>
            <ChevronRight size={12} strokeWidth={1.75} />
          </div>
        </button>
      </div>
    );
  }

  return (
    <div className="au-rail-slot">
      <div className="au-rail-card" data-testid="au-rail-restarting">
        <div className="au-rail-top">
          <span className="au-rail-ico is-spin">
            <RefreshCw size={13} strokeWidth={1.75} />
          </span>
          <span className="au-rail-title">
            {t('autoUpdate.rail.restartingTitle', { version: ver })}
          </span>
        </div>
        <div className="au-rail-sub">
          <span>{t('autoUpdate.rail.restartingSub')}</span>
        </div>
      </div>
    </div>
  );
}
