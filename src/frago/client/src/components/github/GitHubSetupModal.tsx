/**
 * GitHubSetupModal
 *
 * Three-step guided tutorial for connecting GitHub CLI (`gh`) and triggering
 * deterministic `~/.frago` private backup repository auto-initialization:
 *
 * 1. Install GitHub CLI (macOS / Windows / Linux tabs, auto-detected from browser UA/platform).
 * 2. Run `gh auth login` in terminal (4 numbered prompts + 8-char device code + SSH/headless tip + `gh auth status`).
 * 3. Return to WebUI and click "Check now" (also auto-checked on window focus),
 *    calling `checkGhCli(true)` and `triggerDataRepoAutoInit()` with rich feedback
 *    for `initializing`, `ready`, `conflict`, `needs_scope`, and `error`.
 */

import { useCallback, useEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { createPortal } from 'react-dom';
import {
  X,
  ShieldCheck,
  ExternalLink,
  Copy,
  Check,
  Loader2,
  AlertCircle,
  AlertTriangle,
  RefreshCw,
  ChevronDown,
  ChevronRight,
} from 'lucide-react';
import * as api from '@/api';
import type { AutoInitStatus, GhCliStatus } from '@/types/api';

export type TutorialOs = 'macos' | 'windows' | 'linux';

interface GitHubSetupModalProps {
  isOpen: boolean;
  onClose: () => void;
  ghStatus: GhCliStatus | null;
  /** Re-runs upstream gh/data-repo checks so banners and gates update immediately. */
  onStatusChange: () => void | Promise<void>;
  /**
   * When true (e.g. opened from `#/whisper`), only checks `gh` CLI installation & auth
   * status and triggers `onStatusChange` without running `~/.frago` data-repo auto-init.
   * Defaults to `false` to preserve 100% compatibility with DataRepo / GitHubGuardBanner.
   */
  skipDataRepoAutoInit?: boolean;
}

export function detectClientOs(): TutorialOs {
  if (typeof navigator === 'undefined') return 'macos';
  const source = `${navigator.userAgent || ''} ${navigator.platform || ''}`.toLowerCase();
  if (source.includes('win')) return 'windows';
  if (source.includes('mac')) return 'macos';
  if (source.includes('linux') || source.includes('x11')) return 'linux';
  return 'macos';
}

/** Copy that still works on a plain-http page, where navigator.clipboard is undefined. */
async function copyText(value: string): Promise<boolean> {
  try {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(value);
      return true;
    }
  } catch {
    // Fall through to the textarea fallback below.
  }
  try {
    const scratch = document.createElement('textarea');
    scratch.value = value;
    scratch.setAttribute('readonly', '');
    scratch.style.position = 'fixed';
    scratch.style.opacity = '0';
    document.body.appendChild(scratch);
    scratch.select();
    const ok = document.execCommand('copy');
    document.body.removeChild(scratch);
    return ok;
  } catch {
    return false;
  }
}

function SectionTitle({ children }: { children: React.ReactNode }) {
  return (
    <h4 className="text-sm font-semibold text-[var(--text-primary)] mb-2">{children}</h4>
  );
}

function CodeLine({ value }: { value: string }) {
  const { t } = useTranslation();
  const [copied, setCopied] = useState(false);

  const handleCopy = async () => {
    if (await copyText(value)) {
      setCopied(true);
      setTimeout(() => setCopied(false), 1500);
    }
  };

  return (
    <div className="flex items-center gap-2 rounded-md bg-[var(--bg-tertiary)] px-3 py-2">
      <code className="flex-1 min-w-0 overflow-x-auto whitespace-pre text-xs font-mono text-[var(--text-primary)]">
        {value}
      </code>
      <button
        type="button"
        onClick={handleCopy}
        className="shrink-0 text-[var(--text-muted)] hover:text-[var(--text-primary)]"
        aria-label={t('githubGuard.copyCode')}
      >
        {copied ? <Check size={14} /> : <Copy size={14} />}
      </button>
    </div>
  );
}

export default function GitHubSetupModal({
  isOpen,
  onClose,
  ghStatus,
  onStatusChange,
  skipDataRepoAutoInit = false,
}: GitHubSetupModalProps) {
  const { t } = useTranslation();
  const [selectedOs, setSelectedOs] = useState<TutorialOs>(() => detectClientOs());
  const [latestGh, setLatestGh] = useState<GhCliStatus | null>(ghStatus);
  const [installExpanded, setInstallExpanded] = useState<boolean>(!ghStatus?.installed);
  const [checking, setChecking] = useState(false);
  const [checkNotice, setCheckNotice] = useState<'not_installed' | 'not_authenticated' | null>(null);
  const [checkError, setCheckError] = useState<string | null>(null);
  const [autoInit, setAutoInit] = useState<AutoInitStatus | null>(null);

  const checkingRef = useRef(false);
  const mountedRef = useRef(true);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  useEffect(() => {
    setLatestGh(ghStatus);
    setInstallExpanded(!ghStatus?.installed);
  }, [ghStatus]);

  useEffect(() => {
    if (!isOpen) {
      setCheckNotice(null);
      setCheckError(null);
      setAutoInit(null);
      return;
    }
    setSelectedOs(detectClientOs());
    setInstallExpanded(!ghStatus?.installed);
  }, [isOpen, ghStatus?.installed]);

  useEffect(() => {
    if (!isOpen) return;
    const handleEscape = (e: KeyboardEvent) => {
      if (e.key === 'Escape') onClose();
    };
    document.addEventListener('keydown', handleEscape);
    return () => document.removeEventListener('keydown', handleEscape);
  }, [isOpen, onClose]);

  const runCheck = useCallback(
    async (forceAutoInit = false) => {
      if (checkingRef.current) return;
      checkingRef.current = true;
      setChecking(true);
      setCheckError(null);
      setCheckNotice(null);
      try {
        const fresh = await api.checkGhCli(true);
        if (!mountedRef.current) return;
        setLatestGh(fresh);
        await Promise.resolve(onStatusChange());

        if (!fresh.installed) {
          setCheckNotice('not_installed');
          setInstallExpanded(true);
          return;
        }
        if (!fresh.authenticated) {
          setCheckNotice('not_authenticated');
          return;
        }

        if (fresh.verified === false) {
          // Offline / verification unreachable: keep calm & don't block as logged-out.
          return;
        }

        if (!skipDataRepoAutoInit && api.getApiMode() === 'http') {
          const initStatus = await api.triggerDataRepoAutoInit(forceAutoInit);
          if (!mountedRef.current) return;
          setAutoInit(initStatus);
          if (initStatus.state === 'ready') {
            await Promise.resolve(onStatusChange());
          }
        }
      } catch (err) {
        if (mountedRef.current) {
          setCheckError(err instanceof Error ? err.message : String(err));
        }
      } finally {
        checkingRef.current = false;
        if (mountedRef.current) setChecking(false);
      }
    },
    [onStatusChange, skipDataRepoAutoInit]
  );

  // Auto-recheck when the user returns to this browser window/tab after running
  // terminal commands.
  useEffect(() => {
    if (!isOpen) return;
    const onFocus = () => {
      void runCheck(false);
    };
    window.addEventListener('focus', onFocus);
    return () => window.removeEventListener('focus', onFocus);
  }, [isOpen, runCheck]);

  // Poll `/api/data-repo/auto-init` while background initialization is in flight.
  useEffect(() => {
    if (!isOpen || autoInit?.state !== 'initializing') return;
    let cancelled = false;
    const timer = setInterval(async () => {
      try {
        const next = await api.getDataRepoAutoInit();
        if (cancelled || !mountedRef.current) return;
        setAutoInit(next);
        if (next.state === 'ready') {
          await Promise.resolve(onStatusChange());
        }
      } catch (err) {
        console.error('Failed to poll auto-init status:', err);
      }
    }, 1500);
    return () => {
      cancelled = true;
      clearInterval(timer);
    };
  }, [isOpen, autoInit?.state, onStatusChange]);

  const handleRetryAutoInit = useCallback(async () => {
    setChecking(true);
    setCheckError(null);
    try {
      const next = await api.triggerDataRepoAutoInit(true);
      if (!mountedRef.current) return;
      setAutoInit(next);
      if (next.state === 'ready') {
        await Promise.resolve(onStatusChange());
      }
    } catch (err) {
      if (mountedRef.current) {
        setCheckError(err instanceof Error ? err.message : String(err));
      }
    } finally {
      if (mountedRef.current) setChecking(false);
    }
  }, [onStatusChange]);

  if (!isOpen) return null;

  const effectiveGh = latestGh ?? ghStatus;
  const needsInstall = !effectiveGh?.installed;
  const isReadyAuthed = !!effectiveGh?.installed && !!effectiveGh?.authenticated;

  const osTabs: Array<{ id: TutorialOs; label: string }> = [
    { id: 'macos', label: t('githubGuard.osMacos') },
    { id: 'windows', label: t('githubGuard.osWindows') },
    { id: 'linux', label: t('githubGuard.osLinux') },
  ];

  return createPortal(
    <div className="fixed inset-0 z-[1200] flex items-start justify-center overflow-y-auto bg-black/50 p-4 backdrop-blur-sm">
      <div
        role="dialog"
        aria-modal="true"
        aria-label={needsInstall ? t('githubGuard.installTitle') : t('githubGuard.loginTitle')}
        className="my-8 w-full max-w-2xl rounded-lg border border-[var(--border-color)] bg-[var(--bg-base)] shadow-xl"
      >
        {/* Header */}
        <div className="flex items-center justify-between border-b border-[var(--border-color)] p-4">
          <h3 className="flex items-center gap-2 text-lg font-semibold text-[var(--text-primary)]">
            <ShieldCheck size={20} className="text-[var(--accent-primary)]" />
            {needsInstall ? t('githubGuard.installTitle') : t('githubGuard.loginTitle')}
          </h3>
          <button
            type="button"
            onClick={onClose}
            className="text-[var(--text-muted)] transition-colors hover:text-[var(--text-primary)]"
            aria-label={t('githubGuard.close')}
          >
            <X size={20} />
          </button>
        </div>

        <div className="space-y-5 p-5">
          {/* Why frago uses GitHub CLI — factual, zero empty promises */}
          <section>
            <SectionTitle>{t('githubGuard.whyTitle')}</SectionTitle>
            <ul className="space-y-2 text-sm text-[var(--text-secondary)]">
              {[t('githubGuard.why1'), t('githubGuard.why3')].map((line) => (
                <li key={line} className="flex gap-2">
                  <span className="mt-1.5 h-1.5 w-1.5 shrink-0 rounded-full bg-[var(--accent-primary)]" />
                  <span>{line}</span>
                </li>
              ))}
            </ul>
          </section>

          {/* Step 1: Install GitHub CLI (3-OS tabs) */}
          <section className="rounded-md border border-[var(--border-color)] bg-[var(--bg-card)] p-4">
            <div className="flex items-center justify-between gap-2">
              <button
                type="button"
                onClick={() => setInstallExpanded((v) => !v)}
                className="flex items-center gap-1.5 text-left text-sm font-semibold text-[var(--text-primary)]"
                aria-expanded={installExpanded}
              >
                {installExpanded ? <ChevronDown size={15} /> : <ChevronRight size={15} />}
                <span>{t('githubGuard.tutorialStep1Title')}</span>
              </button>
              {!needsInstall && (
                <span className="inline-flex items-center gap-1 rounded-full bg-green-500/10 px-2 py-0.5 text-xs font-medium text-green-600 dark:text-green-400">
                  <Check size={12} />
                  {effectiveGh?.version
                    ? t('githubGuard.ghInstalledBadgeWithVersion', { version: effectiveGh.version })
                    : t('githubGuard.ghInstalledBadge')}
                </span>
              )}
            </div>

            {installExpanded && (
              <div className="mt-3 space-y-3">
                {/* OS Selector Tabs */}
                <div
                  role="tablist"
                  aria-label={t('githubGuard.osTabsLabel')}
                  className="inline-flex rounded-md border border-[var(--border-color)] bg-[var(--bg-tertiary)] p-0.5"
                >
                  {osTabs.map((tab) => {
                    const active = selectedOs === tab.id;
                    return (
                      <button
                        key={tab.id}
                        type="button"
                        role="tab"
                        aria-selected={active}
                        data-testid={`os-tab-${tab.id}`}
                        onClick={() => setSelectedOs(tab.id)}
                        className={`rounded px-3 py-1 text-xs font-medium transition-colors ${
                          active
                            ? 'bg-[var(--bg-base)] text-[var(--text-primary)] shadow-sm'
                            : 'text-[var(--text-secondary)] hover:text-[var(--text-primary)]'
                        }`}
                      >
                        {tab.label}
                      </button>
                    );
                  })}
                </div>

                {selectedOs === 'macos' && (
                  <div className="space-y-2 text-sm text-[var(--text-secondary)]">
                    <p>{t('githubGuard.macosDesc')}</p>
                    <CodeLine value="brew install gh" />
                    <p className="text-xs">
                      {t('githubGuard.officialDownloadHint')}{' '}
                      <a
                        href="https://cli.github.com/"
                        target="_blank"
                        rel="noopener noreferrer"
                        className="inline-flex items-center gap-1 text-[var(--accent-primary)] hover:underline"
                      >
                        cli.github.com
                        <ExternalLink size={12} />
                      </a>
                    </p>
                  </div>
                )}

                {selectedOs === 'windows' && (
                  <div className="space-y-2.5 text-sm text-[var(--text-secondary)]">
                    <p>{t('githubGuard.windowsDesc')}</p>
                    <CodeLine value="winget install --id GitHub.cli" />
                    <p className="text-xs">
                      {t('githubGuard.windowsMsiHint')}{' '}
                      <a
                        href="https://cli.github.com/"
                        target="_blank"
                        rel="noopener noreferrer"
                        className="inline-flex items-center gap-1 text-[var(--accent-primary)] hover:underline"
                      >
                        cli.github.com
                        <ExternalLink size={12} />
                      </a>
                    </p>
                    <div className="flex items-start gap-2 rounded-md border border-accent-warning-border bg-accent-warning-10 p-2.5 text-xs text-[var(--text-primary)]">
                      <AlertTriangle size={14} className="mt-0.5 shrink-0 text-accent-warning" />
                      <span>{t('githubGuard.windowsReopenTerminal')}</span>
                    </div>
                  </div>
                )}

                {selectedOs === 'linux' && (
                  <div className="space-y-2.5 text-sm text-[var(--text-secondary)]">
                    <p>{t('githubGuard.linuxDesc')}</p>
                    <div>
                      <p className="mb-1 text-xs font-medium text-[var(--text-primary)]">
                        {t('githubGuard.linuxDebianLabel')}
                      </p>
                      <CodeLine value="sudo apt update && sudo apt install gh" />
                    </div>
                    <div>
                      <p className="mb-1 text-xs font-medium text-[var(--text-primary)]">
                        {t('githubGuard.linuxFedoraLabel')}
                      </p>
                      <CodeLine value="sudo dnf install gh" />
                    </div>
                    <div>
                      <p className="mb-1 text-xs font-medium text-[var(--text-primary)]">
                        {t('githubGuard.linuxArchLabel')}
                      </p>
                      <CodeLine value="sudo pacman -S github-cli" />
                    </div>
                    <p className="text-xs">
                      {t('githubGuard.officialDownloadHint')}{' '}
                      <a
                        href="https://cli.github.com/"
                        target="_blank"
                        rel="noopener noreferrer"
                        className="inline-flex items-center gap-1 text-[var(--accent-primary)] hover:underline"
                      >
                        cli.github.com
                        <ExternalLink size={12} />
                      </a>
                    </p>
                  </div>
                )}
              </div>
            )}
          </section>

          {/* Step 2: Run `gh auth login` in terminal */}
          <section className="rounded-md border border-[var(--border-color)] bg-[var(--bg-card)] p-4 space-y-3">
            <SectionTitle>{t('githubGuard.tutorialStep2Title')}</SectionTitle>
            <p className="text-sm text-[var(--text-secondary)]">
              {t('githubGuard.tutorialStep2Intro')}
            </p>
            <CodeLine value="gh auth login" />

            <ol className="space-y-1.5 pl-4 text-sm text-[var(--text-secondary)] list-decimal">
              <li>{t('githubGuard.loginChoice1')}</li>
              <li>{t('githubGuard.loginChoice2')}</li>
              <li>{t('githubGuard.loginChoice3')}</li>
              <li>{t('githubGuard.loginChoice4')}</li>
            </ol>

            <div className="rounded-md border border-[var(--border-color)] bg-[var(--bg-base)] p-3 text-xs text-[var(--text-secondary)] space-y-1">
              <p className="font-medium text-[var(--text-primary)]">
                {t('githubGuard.deviceCodeExplainTitle')}
              </p>
              <p>{t('githubGuard.deviceCodeExplainBody')}</p>
              <p className="text-[var(--text-muted)]">{t('githubGuard.headlessTip')}</p>
            </div>

            <div className="space-y-1.5">
              <p className="text-xs font-medium text-[var(--text-primary)]">
                {t('githubGuard.verifyCommandLabel')}
              </p>
              <CodeLine value="gh auth status" />
              <p className="text-xs text-[var(--text-muted)]">
                {t('githubGuard.verifyCommandHint')}
              </p>
            </div>

            {/* No-account escape hatch */}
            <div className="border-t border-[var(--border-color)] pt-2.5 text-xs text-[var(--text-secondary)]">
              <span>{t('githubGuard.noAccountInline')} </span>
              <a
                href="https://github.com/signup"
                target="_blank"
                rel="noopener noreferrer"
                className="inline-flex items-center gap-1 text-[var(--accent-primary)] hover:underline"
              >
                {t('githubGuard.registerLink')}
                <ExternalLink size={12} />
              </a>
            </div>
          </section>

          {/* Step 3: Return to WebUI, recheck & auto-init feedback */}
          <section className="rounded-md border border-[var(--border-color)] bg-[var(--bg-card)] p-4 space-y-3">
            <SectionTitle>{t('githubGuard.tutorialStep3Title')}</SectionTitle>
            <p className="text-sm text-[var(--text-secondary)]">
              {t('githubGuard.tutorialStep3Intro')}
            </p>

            <div className="flex flex-wrap items-center gap-3">
              <button
                type="button"
                onClick={() => void runCheck(false)}
                disabled={checking}
                className="inline-flex items-center gap-2 rounded-md bg-[var(--accent-primary)] px-4 py-2 text-sm font-medium text-[var(--text-on-accent)] transition-opacity hover:opacity-90 disabled:opacity-50"
              >
                {checking ? (
                  <Loader2 size={15} className="animate-spin" />
                ) : (
                  <RefreshCw size={15} />
                )}
                {checking ? t('githubGuard.checkingNow') : t('githubGuard.checkNowBtn')}
              </button>
              <span className="text-xs text-[var(--text-muted)]">
                {t('githubGuard.focusRecheckHint')}
              </span>
            </div>

            {checkError && (
              <div className="flex items-start gap-2 rounded-md border border-accent-error-border bg-accent-error-10 p-3 text-sm">
                <AlertCircle size={16} className="mt-0.5 shrink-0 text-accent-error" />
                <p className="min-w-0 break-words text-[var(--text-secondary)]">{checkError}</p>
              </div>
            )}

            {checkNotice === 'not_installed' && (
              <div className="flex items-start gap-2 rounded-md border border-accent-warning-border bg-accent-warning-10 p-3 text-sm">
                <AlertTriangle size={16} className="mt-0.5 shrink-0 text-accent-warning" />
                <p className="text-[var(--text-secondary)]">
                  {t('githubGuard.stillNotInstalled')}
                </p>
              </div>
            )}

            {checkNotice === 'not_authenticated' && (
              <div className="flex items-start gap-2 rounded-md border border-accent-warning-border bg-accent-warning-10 p-3 text-sm">
                <AlertTriangle size={16} className="mt-0.5 shrink-0 text-accent-warning" />
                <p className="text-[var(--text-secondary)]">
                  {t('githubGuard.stillNotAuthenticated')}
                </p>
              </div>
            )}

            {isReadyAuthed && effectiveGh?.verified === false && (
              <div className="flex items-start gap-2 rounded-md border border-accent-warning-border bg-accent-warning-10 p-3 text-sm">
                <AlertCircle size={16} className="mt-0.5 shrink-0 text-accent-warning" />
                <div className="min-w-0 space-y-1">
                  <p className="font-medium text-[var(--text-primary)]">
                    {t('githubGuard.loginSuccess', {
                      username: effectiveGh.username || 'GitHub',
                    })}
                  </p>
                  <p className="text-[var(--text-secondary)]">
                    {effectiveGh.verify_error || t('githubGuard.unverifiedNotice')}
                  </p>
                </div>
              </div>
            )}

            {isReadyAuthed && effectiveGh?.verified !== false && !autoInit && (
              <div className="flex items-center gap-2 rounded-md border border-green-500/30 bg-green-500/10 p-3 text-sm text-[var(--text-primary)]">
                <Check size={16} className="shrink-0 text-green-500" />
                <span>
                  {t('githubGuard.loginSuccess', {
                    username: effectiveGh.username || 'GitHub',
                  })}
                </span>
              </div>
            )}

            {autoInit?.state === 'initializing' && (
              <div className="flex items-center gap-2 rounded-md border border-[var(--accent-primary-20)] bg-[var(--accent-primary-10)] p-3 text-sm text-[var(--text-primary)]">
                <Loader2 size={16} className="shrink-0 animate-spin text-[var(--accent-primary)]" />
                <span>{t('githubGuard.autoInitInitializing')}</span>
              </div>
            )}

            {autoInit?.state === 'ready' && (
              <div className="flex items-start gap-2 rounded-md border border-green-500/30 bg-green-500/10 p-3 text-sm text-[var(--text-primary)]">
                <Check size={16} className="mt-0.5 shrink-0 text-green-500" />
                <div className="min-w-0 space-y-1">
                  <p>
                    {t('githubGuard.autoInitReady', {
                      username: effectiveGh?.username || 'GitHub',
                    })}
                  </p>
                  {autoInit.remote_url && (
                    <a
                      href={autoInit.remote_url}
                      target="_blank"
                      rel="noopener noreferrer"
                      className="inline-flex items-center gap-1 text-xs text-[var(--accent-primary)] hover:underline"
                    >
                      {autoInit.remote_url}
                      <ExternalLink size={12} />
                    </a>
                  )}
                </div>
              </div>
            )}

            {autoInit?.state === 'conflict' && (
              <div className="flex items-start gap-2 rounded-md border border-accent-error-border bg-accent-error-10 p-3 text-sm">
                <AlertCircle size={16} className="mt-0.5 shrink-0 text-accent-error" />
                <div className="min-w-0 flex-1 space-y-2">
                  <p className="font-medium text-[var(--text-primary)]">
                    {autoInit.conflict_reason === 'public_repo'
                      ? t('githubGuard.autoInitConflictPublicTitle')
                      : t('githubGuard.autoInitConflictNonEmptyTitle')}
                  </p>
                  <p className="text-[var(--text-secondary)]">
                    {autoInit.conflict_reason === 'public_repo'
                      ? t('githubGuard.autoInitConflictPublicBody')
                      : t('githubGuard.autoInitConflictNonEmptyBody')}
                  </p>
                  {autoInit.remote_url && (
                    <a
                      href={autoInit.remote_url}
                      target="_blank"
                      rel="noopener noreferrer"
                      className="inline-flex items-center gap-1 text-xs text-[var(--accent-primary)] hover:underline"
                    >
                      {autoInit.remote_url}
                      <ExternalLink size={12} />
                    </a>
                  )}
                  {autoInit.recommended_command && (
                    <CodeLine value={autoInit.recommended_command} />
                  )}
                </div>
              </div>
            )}

            {autoInit?.state === 'needs_scope' && (
              <div className="flex items-start gap-2 rounded-md border border-accent-warning-border bg-accent-warning-10 p-3 text-sm">
                <AlertTriangle size={16} className="mt-0.5 shrink-0 text-accent-warning" />
                <div className="min-w-0 flex-1 space-y-2">
                  <p className="font-medium text-[var(--text-primary)]">
                    {t('githubGuard.autoInitNeedsScopeTitle')}
                  </p>
                  <p className="text-[var(--text-secondary)]">
                    {t('githubGuard.autoInitNeedsScopeBody')}
                  </p>
                  <CodeLine value={autoInit.recommended_command || 'gh auth refresh -s repo'} />
                </div>
              </div>
            )}

            {autoInit?.state === 'error' && (
              <div className="flex items-start gap-2 rounded-md border border-accent-error-border bg-accent-error-10 p-3 text-sm">
                <AlertCircle size={16} className="mt-0.5 shrink-0 text-accent-error" />
                <div className="min-w-0 flex-1 space-y-2">
                  <p className="font-medium text-[var(--text-primary)]">
                    {t('githubGuard.autoInitErrorTitle')}
                  </p>
                  <p className="break-words text-[var(--text-secondary)]">
                    {autoInit.error || autoInit.message}
                  </p>
                  <button
                    type="button"
                    onClick={() => void handleRetryAutoInit()}
                    disabled={checking}
                    className="inline-flex items-center gap-1.5 rounded-md border border-[var(--border-color)] bg-[var(--bg-base)] px-3 py-1.5 text-xs font-medium text-[var(--text-primary)] hover:bg-[var(--bg-tertiary)] disabled:opacity-50"
                  >
                    <RefreshCw size={12} />
                    {t('githubGuard.retryAutoInit')}
                  </button>
                </div>
              </div>
            )}
          </section>
        </div>
      </div>
    </div>,
    document.body
  );
}
