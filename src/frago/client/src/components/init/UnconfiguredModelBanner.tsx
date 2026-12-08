import { useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { AlertTriangle, ArrowRight, X } from 'lucide-react';
import { getCliAgentsStatus, getProfiles } from '@/api/client';

interface UnconfiguredModelBannerProps {
  onOpenInitWizard: () => void;
}

/**
 * G6: Persistent top banner shown in the workbench when the user skipped first-run
 * setup on a bare machine (no saved AI provider profiles and no external CLI installed).
 */
export function UnconfiguredModelBanner({ onOpenInitWizard }: UnconfiguredModelBannerProps) {
  const { t } = useTranslation();
  const [needsConfig, setNeedsConfig] = useState(false);
  const [dismissed, setDismissed] = useState(false);

  useEffect(() => {
    let alive = true;
    Promise.all([
      getProfiles().catch(() => ({ profiles: [] })),
      getCliAgentsStatus().catch(() => ({ agents: [] })),
    ]).then(([profRes, cliRes]) => {
      if (!alive) return;
      const hasProfile = (profRes.profiles?.length ?? 0) > 0;
      const hasInstalledCli = (cliRes.agents ?? []).some((a) => a.installed);
      setNeedsConfig(!hasProfile && !hasInstalledCli);
    });
    return () => {
      alive = false;
    };
  }, []);

  if (!needsConfig || dismissed) {
    return null;
  }

  return (
    <div
      data-testid="unconfigured-model-banner"
      role="status"
      className="flex items-center justify-between gap-3 border-b border-[rgba(245,158,11,0.3)] bg-[rgba(245,158,11,0.1)] px-4 py-2 text-[12px] text-[var(--text-primary)]"
    >
      <div className="flex min-w-0 items-center gap-2">
        <AlertTriangle size={14} className="shrink-0 text-[var(--accent-warning)]" />
        <span className="truncate">{t('setupWizard.unconfiguredBannerText')}</span>
      </div>
      <div className="flex shrink-0 items-center gap-2">
        <button
          type="button"
          data-testid="unconfigured-banner-cta"
          onClick={onOpenInitWizard}
          className="inline-flex items-center gap-1 rounded-[5px] bg-[var(--accent-primary)] px-2.5 py-1 text-[11px] font-medium text-white hover:opacity-90"
        >
          <span>{t('setupWizard.unconfiguredBannerCta')}</span>
          <ArrowRight size={12} />
        </button>
        <button
          type="button"
          aria-label={t('common.close')}
          onClick={() => setDismissed(true)}
          className="rounded p-1 text-[var(--text-muted)] hover:bg-[var(--bg-hover)] hover:text-[var(--text-primary)]"
        >
          <X size={13} />
        </button>
      </div>
    </div>
  );
}
