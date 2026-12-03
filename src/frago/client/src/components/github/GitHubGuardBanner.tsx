/**
 * GitHubGuardBanner
 *
 * Sits above everything else on the 8093 page whenever the GitHub CLI is
 * missing or logged out. There is deliberately no dismiss button and no
 * "don't show again": the thing it is warning about — a working directory
 * with no backup anywhere — does not stop being true because the notice was
 * closed once, and the user only finds out it mattered after a disk dies.
 *
 * It disappears on its own the moment gh is installed and authenticated.
 *
 * Server mode only. The desktop shell talks to gh through its own native
 * path and never reaches these endpoints.
 */

import { useCallback, useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { ShieldAlert, BookOpen, LogIn, RefreshCw } from 'lucide-react';
import * as api from '@/api';
import { getApiMode } from '@/api';
import type { GhCliStatus } from '@/types/api';
import GitHubSetupModal from './GitHubSetupModal';
import './github.css';

/** How often to re-check, so a login finished in a terminal clears the banner too. */
const POLL_INTERVAL_MS = 30_000;

export default function GitHubGuardBanner() {
  const { t } = useTranslation();
  const [status, setStatus] = useState<GhCliStatus | null>(null);
  const [checking, setChecking] = useState(false);
  const [modalOpen, setModalOpen] = useState(false);

  const serverMode = getApiMode() === 'http';

  const refresh = useCallback(async (force = false) => {
    setChecking(true);
    try {
      setStatus(await api.checkGhCli(force));
    } catch (err) {
      // A failed check is not evidence of anything: leave the last known
      // answer alone rather than flashing a warning at someone who is fine.
      console.error('Failed to check gh CLI status:', err);
    } finally {
      setChecking(false);
    }
  }, []);

  useEffect(() => {
    if (!serverMode) return;
    void refresh(false);
    const timer = setInterval(() => void refresh(false), POLL_INTERVAL_MS);
    // Coming back to the tab is the usual moment after installing or logging
    // in elsewhere, so bypass the 5s cache then rather than waiting.
    const onFocus = () => void refresh(true);
    window.addEventListener('focus', onFocus);
    return () => {
      clearInterval(timer);
      window.removeEventListener('focus', onFocus);
    };
  }, [serverMode, refresh]);

  const handlePrimary = useCallback(() => {
    setModalOpen(true);
  }, []);

  if (!serverMode || !status) return null;
  if (status.installed && status.authenticated) return null;

  const needsInstall = !status.installed;

  return (
    <>
      <div className="github-banner">
        <div className="flex min-w-0 items-start gap-3">
          <ShieldAlert size={18} className="github-banner-icon" />
          <div className="min-w-0">
            <p className="text-sm font-medium text-[var(--text-primary)]">
              {needsInstall
                ? t('githubGuard.bannerNotInstalledTitle')
                : t('githubGuard.bannerNotAuthTitle')}
            </p>
            <p className="mt-0.5 text-xs text-[var(--text-secondary)]">
              {needsInstall
                ? t('githubGuard.bannerNotInstalledText')
                : t('githubGuard.bannerNotAuthText')}
            </p>
          </div>
        </div>

        <div className="flex shrink-0 items-center gap-2">
          <button
            type="button"
            onClick={handlePrimary}
            className="github-banner-action"
          >
            {needsInstall ? <BookOpen size={14} /> : <LogIn size={14} />}
            {needsInstall
              ? t('githubGuard.openInstallGuide')
              : t('githubGuard.loginNow')}
          </button>
          <button
            type="button"
            onClick={() => setModalOpen(true)}
            className="text-xs text-[var(--text-secondary)] underline-offset-2 hover:underline"
          >
            {t('githubGuard.learnMore')}
          </button>
          <button
            type="button"
            onClick={() => void refresh(true)}
            disabled={checking}
            className="ui-icon-btn"
            aria-label={t('githubGuard.recheck')}
            title={t('githubGuard.recheck')}
          >
            <RefreshCw size={14} className={checking ? 'animate-spin' : undefined} />
          </button>
        </div>
      </div>

      <GitHubSetupModal
        isOpen={modalOpen}
        onClose={() => setModalOpen(false)}
        ghStatus={status}
        onStatusChange={() => refresh(true)}
      />
    </>
  );
}
