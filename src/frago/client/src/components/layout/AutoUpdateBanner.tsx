/**
 * AutoUpdateBanner — 驾驶舱内容区顶部的单行可收起轻提示条（38px）。
 *
 * - 仅在 `ready_to_restart` 且用户未点「稍后」时显示；点「稍后」仅收起顶条，
 *   侧栏底部的品牌绿入口持续保留。
 * - 在 `restarting` 态呈现柔和过渡条，告知正在平滑重启且 Agent 会话与虚拟桌面不受影响。
 */

import { useMemo } from 'react';
import { useTranslation } from 'react-i18next';
import { Check, RefreshCw } from 'lucide-react';
import { useDataStore } from '@/stores/dataStore';
import { useUIStore } from '@/stores/uiStore';
import { formatVersionTag, getAutoUpdatePreview } from './autoUpdatePreview';

export default function AutoUpdateBanner() {
  const { t } = useTranslation();
  const realStatus = useDataStore((s) => s.updateStatus);
  const dismissed = useDataStore((s) => s.updateBannerDismissed);
  const setDismissed = useDataStore((s) => s.setUpdateBannerDismissed);
  const setModalOpen = useDataStore((s) => s.setUpdateModalOpen);
  const showToast = useUIStore((s) => s.showToast);

  const preview = useMemo(() => getAutoUpdatePreview(), []);
  const status = preview?.status ?? realStatus;
  const isDismissed = preview ? preview.bannerDismissed || dismissed : dismissed;

  if (!status) return null;
  if (status.eligibility_reason === 'local_build') return null;

  const ver = formatVersionTag(status.installed_version || status.target_version);

  if (status.status === 'restarting') {
    return (
      <div
        className="au-top-banner is-restarting"
        data-testid="au-top-banner-restarting"
        role="status"
        aria-live="polite"
      >
        <span className="au-top-banner-ico is-spin">
          <RefreshCw size={14} strokeWidth={1.75} />
        </span>
        <span className="au-top-banner-txt">
          {t('autoUpdate.banner.restartingPrefix')}{' '}
          <span className="ver">{ver}</span>
          {t('autoUpdate.banner.restartingSuffix')}
        </span>
      </div>
    );
  }

  if (status.status !== 'ready_to_restart' || isDismissed) return null;

  const handleLater = () => {
    setDismissed(true);
    showToast(t('autoUpdate.banner.dismissedToast'), 'info');
  };

  return (
    <div
      className="au-top-banner"
      data-testid="au-top-banner"
      role="status"
      aria-live="polite"
    >
      <span className="au-top-banner-ico">
        <Check size={14} strokeWidth={2} />
      </span>
      <span className="au-top-banner-txt">
        Frago <span className="ver">{ver}</span> {t('autoUpdate.banner.readySuffix')}
      </span>
      <span className="au-top-banner-acts">
        <button
          type="button"
          className="au-btn au-btn--primary"
          data-testid="au-banner-restart"
          onClick={() => setModalOpen(true)}
        >
          {t('autoUpdate.banner.restartNow')}
        </button>
        <button
          type="button"
          className="au-btn au-btn--ghost"
          data-testid="au-banner-later"
          onClick={handleLater}
        >
          {t('autoUpdate.banner.later')}
        </button>
      </span>
    </div>
  );
}
