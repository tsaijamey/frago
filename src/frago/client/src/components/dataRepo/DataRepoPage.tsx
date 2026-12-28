/**
 * DataRepoPage — 数据仓库
 *
 * Answers one question: is my work backed up, and if not, how much is waiting?
 * Then offers the one action that changes the answer.
 *
 * Two things shape the design more than anything else:
 *
 * - **Scale.** A working directory in daily use accumulates tens of thousands
 *   of pending files. A flat list of them is not information, it is a wall.
 *   The rollup by area is the primary view — "sessions/ 23,700" is what tells
 *   someone what is going on; the file list is a sample underneath it.
 * - **The GitHub prerequisite.** Without gh installed and signed in there is
 *   no repository to push to, so the page does not pretend otherwise: it shows
 *   the setup path and nothing else, handing off to the same tutorial flow the
 *   banner uses rather than inventing a second one.
 */

import { useCallback, useEffect, useMemo, useState } from 'react';
import { useTranslation } from 'react-i18next';
import PageHeader from '@/components/layout/PageHeader';
import {
  UploadCloud,
  RefreshCw,
  Loader2,
  ShieldAlert,
  CheckCircle2,
  AlertCircle,
  AlertTriangle,
  GitBranch,
  ExternalLink,
  ChevronDown,
  ChevronRight,
  Search,
  Copy,
  Check,
  X,
} from 'lucide-react';
import * as api from '@/api';
import { useAppStore } from '@/stores/appStore';
import type {
  AreaCount,
  AutoInitStatus,
  DataRepoStatus,
  GhCliStatus,
  PendingFile,
  SyncTask,
} from '@/types/api';
import GitHubSetupModal from '@/components/github/GitHubSetupModal';
import SyncDialog from './SyncDialog';

/** While a sync or auto-init runs, status changes under us; follow along. */
const POLL_RUNNING_MS = 5_000;
const POLL_IDLE_MS = 60_000;

const STATUS_STYLES: Record<string, string> = {
  modified: 'text-[var(--text-secondary)]',
  deleted: 'text-[var(--text-secondary)]',
  conflicted: 'text-[var(--text-secondary)]',
};
const STATUS_MUTED = 'text-[var(--text-muted)]';

/** Order the breakdown is spelled out in, under "Files pending" and on group heads. */
const KIND_ORDER = ['modified', 'added', 'untracked', 'deleted', 'renamed', 'copied', 'conflicted'] as const;

/** Rows listed per directory group before "N more in …". */
const GROUP_ROWS = 8;
/** The two biggest directories open by default; the rest start folded. */
const GROUPS_OPEN_BY_DEFAULT = 2;

function areaOf(path: string): string {
  const slash = path.indexOf('/');
  if (slash < 0) return path;
  const head = path.slice(0, slash);
  return slash < path.length - 1 ? `${head}/` : head;
}

interface FileGroup {
  area: string;
  total: number;
  rows: PendingFile[];
  counts: Record<string, number> | null;
}

function buildGroups(rollup: AreaCount[], files: PendingFile[]): FileGroup[] {
  const fromFlat = new Map<string, PendingFile[]>();
  for (const file of files) {
    const area = areaOf(file.path);
    const bucket = fromFlat.get(area);
    if (bucket) bucket.push(file);
    else fromFlat.set(area, [file]);
  }
  if (import.meta.env.DEV) {
    const known = new Set(rollup.map((a) => a.area));
    const stray = [...fromFlat.keys()].filter((area) => !known.has(area));
    if (stray.length) console.warn('DataRepoPage: sample paths outside the rollup', stray);
  }

  return rollup.map((a) => {
    if (a.sample && a.counts) {
      return { area: a.area, total: a.count, rows: a.sample, counts: a.counts };
    }
    const rows = fromFlat.get(a.area) ?? [];
    let counts: Record<string, number> | null = null;
    if (rows.length === a.count) {
      counts = {};
      for (const row of rows) counts[row.status] = (counts[row.status] ?? 0) + 1;
    }
    return { area: a.area, total: a.count, rows, counts };
  });
}

function CopyableCommand({ value }: { value: string }) {
  const { t } = useTranslation();
  const [copied, setCopied] = useState(false);

  const handleCopy = async () => {
    try {
      await navigator.clipboard?.writeText(value);
      setCopied(true);
      setTimeout(() => setCopied(false), 1500);
    } catch {
      // Clipboard may be unavailable on plain HTTP; command stays visible to select manually.
    }
  };

  return (
    <div className="flex items-center gap-2 rounded-md bg-[var(--bg-tertiary)] px-3 py-1.5">
      <code className="flex-1 min-w-0 overflow-x-auto whitespace-pre text-xs font-mono text-[var(--text-primary)]">
        {value}
      </code>
      <button
        type="button"
        onClick={() => void handleCopy()}
        className="shrink-0 text-[var(--text-muted)] hover:text-[var(--text-primary)]"
        aria-label={t('githubGuard.copyCode')}
      >
        {copied ? <Check size={13} /> : <Copy size={13} />}
      </button>
    </div>
  );
}

function AutoInitBanner({
  autoInit,
  retrying,
  onRetry,
}: {
  autoInit: AutoInitStatus;
  retrying: boolean;
  onRetry: () => void;
}) {
  const { t } = useTranslation();

  if (autoInit.state === 'initializing') {
    return (
      <div className="flex items-center gap-2 rounded-md border border-[var(--accent-primary-20)] bg-[var(--accent-primary-10)] p-3 text-sm">
        <Loader2 size={16} className="shrink-0 animate-spin text-[var(--accent-primary)]" />
        <span className="text-[var(--text-primary)]">{t('dataRepo.autoInit.initializing')}</span>
      </div>
    );
  }

  if (autoInit.state === 'conflict') {
    const isPublic = autoInit.conflict_reason === 'public_repo';
    return (
      <div className="flex items-start gap-2 rounded-md border border-accent-error-border bg-accent-error-10 p-3 text-sm">
        <AlertCircle size={16} className="mt-0.5 shrink-0 text-accent-error" />
        <div className="min-w-0 flex-1 space-y-2">
          <p className="font-medium text-[var(--text-primary)]">
            {isPublic
              ? t('dataRepo.autoInit.conflictPublicTitle')
              : t('dataRepo.autoInit.conflictNonEmptyTitle')}
          </p>
          <p className="text-[var(--text-secondary)]">
            {isPublic
              ? t('dataRepo.autoInit.conflictPublicBody')
              : t('dataRepo.autoInit.conflictNonEmptyBody')}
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
          {autoInit.recommended_command && <CopyableCommand value={autoInit.recommended_command} />}
        </div>
      </div>
    );
  }

  if (autoInit.state === 'needs_scope') {
    return (
      <div className="flex items-start gap-2 rounded-md border border-accent-warning-border bg-accent-warning-10 p-3 text-sm">
        <AlertTriangle size={16} className="mt-0.5 shrink-0 text-accent-warning" />
        <div className="min-w-0 flex-1 space-y-2">
          <p className="font-medium text-[var(--text-primary)]">
            {t('dataRepo.autoInit.needsScopeTitle')}
          </p>
          <p className="text-[var(--text-secondary)]">
            {t('dataRepo.autoInit.needsScopeBody')}
          </p>
          <CopyableCommand value={autoInit.recommended_command || 'gh auth refresh -s repo'} />
          <button
            type="button"
            onClick={onRetry}
            disabled={retrying}
            className="inline-flex items-center gap-1.5 rounded-md border border-[var(--border-color)] bg-[var(--bg-base)] px-3 py-1.5 text-xs font-medium text-[var(--text-primary)] hover:bg-[var(--bg-tertiary)] disabled:opacity-50"
          >
            <RefreshCw size={12} className={retrying ? 'animate-spin' : undefined} />
            {t('dataRepo.autoInit.retry')}
          </button>
        </div>
      </div>
    );
  }

  if (autoInit.state === 'error') {
    return (
      <div className="flex items-start gap-2 rounded-md border border-accent-error-border bg-accent-error-10 p-3 text-sm">
        <AlertCircle size={16} className="mt-0.5 shrink-0 text-accent-error" />
        <div className="min-w-0 flex-1 space-y-2">
          <p className="font-medium text-[var(--text-primary)]">
            {t('dataRepo.autoInit.errorTitle')}
          </p>
          <p className="break-words text-[var(--text-secondary)]">
            {autoInit.error || autoInit.message}
          </p>
          <button
            type="button"
            onClick={onRetry}
            disabled={retrying}
            className="inline-flex items-center gap-1.5 rounded-md border border-[var(--border-color)] bg-[var(--bg-base)] px-3 py-1.5 text-xs font-medium text-[var(--text-primary)] hover:bg-[var(--bg-tertiary)] disabled:opacity-50"
          >
            <RefreshCw size={12} className={retrying ? 'animate-spin' : undefined} />
            {t('dataRepo.autoInit.retry')}
          </button>
        </div>
      </div>
    );
  }

  return null;
}

export default function DataRepoPage({
  compactInV2 = false,
}: { compactInV2?: boolean } = {}) {
  const { t, i18n } = useTranslation();
  const switchPage = useAppStore((state) => state.switchPage);

  const [gh, setGh] = useState<GhCliStatus | null>(null);
  const [ghChecked, setGhChecked] = useState(false);
  const [status, setStatus] = useState<DataRepoStatus | null>(null);
  const [loading, setLoading] = useState(true);
  const [refreshing, setRefreshing] = useState(false);
  const [running, setRunning] = useState(false);
  const [retryingInit, setRetryingInit] = useState(false);
  const [task, setTask] = useState<SyncTask | null>(null);
  const [ghModalOpen, setGhModalOpen] = useState(false);
  const [syncDialogOpen, setSyncDialogOpen] = useState(false);

  const ghReady = !!gh?.installed && !!gh?.authenticated;
  const autoInitializing = status?.auto_init?.state === 'initializing';

  const loadGh = useCallback(async (force = false) => {
    try {
      setGh(await api.checkGhCli(force));
    } catch (err) {
      console.error('Failed to check gh status:', err);
    } finally {
      setGhChecked(true);
    }
  }, []);

  const loadStatus = useCallback(async () => {
    setRefreshing(true);
    try {
      const [repo, sync] = await Promise.all([
        api.getDataRepoStatus(),
        api.getDataRepoSyncStatus(),
      ]);
      setStatus(repo);
      setRunning(sync.running);
      if (sync.task) setTask(sync.task);
    } catch (err) {
      console.error('Failed to load data repo status:', err);
    } finally {
      setRefreshing(false);
      setLoading(false);
    }
  }, []);

  const handleRetryAutoInit = useCallback(async () => {
    setRetryingInit(true);
    try {
      const next = await api.triggerDataRepoAutoInit(true);
      setStatus((prev) => (prev ? { ...prev, auto_init: next } : prev));
      await loadStatus();
    } catch (err) {
      console.error('Failed to trigger data repo auto-init:', err);
    } finally {
      setRetryingInit(false);
    }
  }, [loadStatus]);

  useEffect(() => {
    void loadGh(false);
  }, [loadGh]);

  useEffect(() => {
    if (!ghReady) {
      setLoading(false);
      return;
    }
    void loadStatus();
    const interval = running || autoInitializing ? POLL_RUNNING_MS : POLL_IDLE_MS;
    const timer = setInterval(() => void loadStatus(), interval);
    return () => clearInterval(timer);
  }, [ghReady, running, autoInitializing, loadStatus]);

  const handleStarted = useCallback((started: SyncTask | null) => {
    setTask(started);
    setRunning(true);
  }, []);

  const [openAreas, setOpenAreas] = useState<Record<string, boolean>>({});

  const counts = useMemo(() => status?.counts ?? {}, [status?.counts]);
  const deletions = counts.deleted ?? 0;
  const describeCounts = useCallback(
    (source: Record<string, number>) =>
      KIND_ORDER.filter((key) => source[key])
        .map((key) => `${source[key].toLocaleString()} ${t(`dataRepo.status.${key}`)}`)
        .join(' · '),
    [t]
  );

  const groups = useMemo(
    () => (status ? buildGroups(status.rollup, status.files) : []),
    [status]
  );

  const [fileQuery, setFileQuery] = useState('');
  const visibleGroups = useMemo(() => {
    const q = fileQuery.trim().toLowerCase();
    if (!q) return groups;
    return groups
      .map((group) => ({
        ...group,
        rows: group.rows.filter((row) => row.path.toLowerCase().includes(q)),
      }))
      .filter((group) => group.rows.length > 0);
  }, [groups, fileQuery]);
  const maxArea = useMemo(
    () => (status ? Math.max(0, ...status.rollup.map((a) => a.count)) : 0),
    [status]
  );
  const lastCommitAt = useMemo(() => {
    const when = status?.last_commit?.committed_at;
    if (!when) return null;
    const date = new Date(when);
    if (Number.isNaN(date.getTime())) return null;
    return new Intl.DateTimeFormat(i18n?.language, {
      month: 'short',
      day: 'numeric',
      hour: '2-digit',
      minute: '2-digit',
      hourCycle: 'h23',
    }).format(date);
  }, [status?.last_commit?.committed_at, i18n?.language]);

  if (!ghChecked) {
    return (
      <div className="flex flex-1 items-center justify-center p-8">
        <span className="flex items-center gap-2 text-sm text-[var(--text-secondary)]">
          <Loader2 size={16} className="animate-spin" />
          {t('dataRepo.loading')}
        </span>
      </div>
    );
  }

  // ---- gate: no GitHub, no backup ----
  if (!ghReady) {
    return (
      <div className="flex flex-1 flex-col items-center justify-center p-8">
        <div className="w-full max-w-lg rounded-lg border border-[var(--border-color)] bg-[var(--bg-card)] p-6 text-center">
          <ShieldAlert size={32} className="mx-auto mb-3 text-[var(--accent-warning)]" />
          <h2 className="text-lg font-semibold text-[var(--text-primary)]">
            {t('dataRepo.ghGateTitle')}
          </h2>
          <p className="mx-auto mt-2 max-w-md text-sm text-[var(--text-secondary)]">
            {gh && !gh.installed
              ? t('dataRepo.ghGateNotInstalled')
              : t('dataRepo.ghGateNotAuthenticated')}
          </p>
          <button
            type="button"
            onClick={() => setGhModalOpen(true)}
            className="mt-4 inline-flex items-center gap-1.5 rounded-md bg-[var(--accent-primary)] px-4 py-2 text-sm font-medium text-[var(--text-on-accent)] hover:opacity-90"
          >
            <UploadCloud size={16} />
            {gh && !gh.installed ? t('dataRepo.ghGateInstall') : t('dataRepo.ghGateLogin')}
          </button>
        </div>

        <GitHubSetupModal
          isOpen={ghModalOpen}
          onClose={() => setGhModalOpen(false)}
          ghStatus={gh}
          onStatusChange={() => loadGh(true)}
        />
      </div>
    );
  }

  const missingOrigin = !!status?.configured && status.has_origin === false;

  return (
    <div className="flex flex-1 flex-col overflow-hidden">
      <PageHeader
        compact={compactInV2}
        title={t('dataRepo.title')}
        meta={
          status?.remote_url ? (
            <a
              href={status.remote_url}
              target="_blank"
              rel="noopener noreferrer"
              className="inline-flex items-center gap-1 !text-inherit hover:underline"
            >
              {status.remote_url.replace(/^https:\/\/github\.com\//, '')}
              <ExternalLink size={11} />
            </a>
          ) : undefined
        }
        secondary={
          <button
            type="button"
            onClick={() => void loadStatus()}
            disabled={refreshing}
            className="page-header-btn page-header-btn--icon page-header-btn--ghost"
            aria-label={t('dataRepo.refresh')}
            title={t('dataRepo.refresh')}
          >
            <RefreshCw size={14} className={refreshing ? 'animate-spin' : undefined} />
          </button>
        }
        primary={{
          label: running ? t('dataRepo.syncing') : t('dataRepo.syncButton'),
          icon: running ? <Loader2 size={14} className="animate-spin" /> : <UploadCloud size={14} />,
          onClick: () => setSyncDialogOpen(true),
          disabled: running || !status?.configured || status?.has_origin === false,
        }}
      />

      <div className="page-scroll flex-1 p-5">
        <div className="mx-auto w-full max-w-[960px] space-y-4">
        {loading && !status ? (
          <div className="flex items-center gap-2 text-sm text-[var(--text-secondary)]">
            <Loader2 size={16} className="animate-spin" />
            {t('dataRepo.loading')}
          </div>
        ) : !status?.configured ? (
          <div className="space-y-3">
            <div className="flex items-start gap-2 rounded-md border border-accent-warning-border bg-accent-warning-10 p-4 text-sm">
              <AlertCircle size={16} className="mt-0.5 shrink-0 text-accent-warning" />
              <div className="min-w-0 flex-1 space-y-2">
                <p className="font-medium text-[var(--text-primary)]">
                  {t('dataRepo.notConfiguredTitle')}
                </p>
                <p className="text-[var(--text-secondary)]">
                  {t('dataRepo.notConfiguredBody', { path: status?.repo_path })}
                </p>
                {(!status?.auto_init || status.auto_init.state === 'idle') && gh?.verified !== false && (
                  <button
                    type="button"
                    onClick={() => void handleRetryAutoInit()}
                    disabled={retryingInit}
                    className="inline-flex items-center gap-1.5 rounded-md bg-[var(--accent-primary)] px-3 py-1.5 text-xs font-medium text-[var(--text-on-accent)] hover:opacity-90 disabled:opacity-50"
                  >
                    {retryingInit ? (
                      <Loader2 size={12} className="animate-spin" />
                    ) : (
                      <RefreshCw size={12} />
                    )}
                    {t('dataRepo.autoInit.triggerNow')}
                  </button>
                )}
              </div>
            </div>
            {status?.auto_init && (
              <AutoInitBanner
                autoInit={status.auto_init}
                retrying={retryingInit}
                onRetry={() => void handleRetryAutoInit()}
              />
            )}
          </div>
        ) : (
          <>
            {status.auto_init && status.auto_init.state !== 'ready' && status.auto_init.state !== 'idle' && (
              <AutoInitBanner
                autoInit={status.auto_init}
                retrying={retryingInit}
                onRetry={() => void handleRetryAutoInit()}
              />
            )}

            {missingOrigin && (
              <div className="flex items-start gap-2 rounded-md border border-accent-warning-border bg-accent-warning-10 p-3 text-sm">
                <AlertTriangle size={16} className="mt-0.5 shrink-0 text-accent-warning" />
                <div className="min-w-0 flex-1 space-y-1.5">
                  <p className="font-medium text-[var(--text-primary)]">
                    {t('dataRepo.noOriginTitle')}
                  </p>
                  <p className="text-[var(--text-secondary)]">
                    {t('dataRepo.noOriginBody')}
                  </p>
                  {(!status.auto_init || status.auto_init.state === 'idle') && gh?.verified !== false && (
                    <button
                      type="button"
                      onClick={() => void handleRetryAutoInit()}
                      disabled={retryingInit}
                      className="inline-flex items-center gap-1.5 rounded-md border border-[var(--border-color)] bg-[var(--bg-base)] px-3 py-1.5 text-xs font-medium text-[var(--text-primary)] hover:bg-[var(--bg-tertiary)] disabled:opacity-50"
                    >
                      <RefreshCw size={12} className={retryingInit ? 'animate-spin' : undefined} />
                      {t('dataRepo.autoInit.triggerNow')}
                    </button>
                  )}
                </div>
              </div>
            )}

            {running && (
              <div className="flex items-start gap-2 rounded-md border border-[var(--accent-primary-20)] bg-[var(--accent-primary-10)] p-3 text-sm">
                <Loader2 size={16} className="mt-0.5 shrink-0 animate-spin text-[var(--accent-primary)]" />
                <div className="min-w-0">
                  <p className="font-medium text-[var(--text-primary)]">
                    {t('dataRepo.runningTitle')}
                  </p>
                  <p className="mt-1 text-[var(--text-secondary)]">
                    {t('dataRepo.runningBody')}
                  </p>
                  {task?.instruction && (
                    <p className="mt-1 text-xs text-[var(--text-muted)]">
                      {t('dataRepo.runningInstruction', { instruction: task.instruction })}
                    </p>
                  )}
                  <button
                    type="button"
                    onClick={() => switchPage('session_workbench')}
                    className="mt-2 text-xs text-[var(--accent-primary)] hover:underline"
                  >
                    {t('dataRepo.openWorkbench')}
                  </button>
                </div>
              </div>
            )}

            {gh && gh.verified === false && (
              <div className="flex items-start gap-2 rounded-md border border-accent-warning-border bg-accent-warning-10 p-3 text-sm">
                <AlertCircle size={16} className="mt-0.5 shrink-0 text-accent-warning" />
                <p className="min-w-0 text-[var(--text-secondary)]">
                  {gh.verify_error || t('dataRepo.unverified')}
                </p>
              </div>
            )}

            {status.error && (
              <div className="flex items-start gap-2 rounded-md border border-accent-error-border bg-accent-error-10 p-3 text-sm">
                <AlertCircle size={16} className="mt-0.5 shrink-0 text-accent-error" />
                <p className="min-w-0 break-words text-[var(--text-secondary)]">{status.error}</p>
              </div>
            )}

            <div className="grid grid-cols-2 gap-2.5 md:grid-cols-[1.2fr_0.8fr_0.8fr_1.6fr]">
              <div className="ui-bezel-card !p-3.5">
                <p className="text-[11px] text-[var(--text-muted)]">{t('dataRepo.pending')}</p>
                <p className="text-[20px] font-semibold leading-[1.3] tabular-nums text-[var(--text-primary)]">
                  {status.pending_total.toLocaleString()}
                </p>
                {status.pending_total > 0 && (
                  <p className="truncate text-[11px] text-[var(--text-muted)]">{describeCounts(counts)}</p>
                )}
              </div>
              <div className="ui-bezel-card !p-3.5">
                <p className="text-[11px] text-[var(--text-muted)]">{t('dataRepo.unpushed')}</p>
                <p
                  className={`text-[20px] font-semibold leading-[1.3] tabular-nums ${
                    status.ahead > 0 ? 'text-[var(--accent-warning)]' : 'text-[var(--text-primary)]'
                  }`}
                >
                  {status.ahead.toLocaleString()}
                </p>
                <div className="flex items-center gap-1.5 text-[11px] text-[var(--text-muted)]">
                  <span>{t('dataRepo.behind', { count: status.behind })}</span>
                  {status.ahead > 0 && (
                    <button
                      type="button"
                      className="fix-btn warn"
                      onClick={() => setSyncDialogOpen(true)}
                      disabled={running || status.has_origin === false}
                      data-testid="data-push-now"
                    >
                      {t('dataRepo.pushNow')}
                    </button>
                  )}
                </div>
              </div>
              <div className="ui-bezel-card !p-3.5">
                <p className="text-[11px] text-[var(--text-muted)]">{t('dataRepo.branch')}</p>
                <p
                  className="flex items-center gap-1.5 truncate text-sm font-medium leading-[30px] text-[var(--text-primary)]"
                  title={status.branch ?? undefined}
                >
                  <GitBranch size={13} className="shrink-0 text-[var(--text-muted)]" />
                  <span className="truncate">{status.branch}</span>
                </p>
              </div>
              <div className="ui-bezel-card !p-3.5">
                <p className="truncate text-[11px] text-[var(--text-muted)]">
                  {status.last_commit && lastCommitAt
                    ? t('dataRepo.lastCommitAt', { when: lastCommitAt })
                    : t('dataRepo.lastCommit')}
                </p>
                <p
                  className="truncate text-sm font-medium leading-[30px] text-[var(--text-primary)]"
                  title={status.last_commit?.subject}
                >
                  {status.last_commit?.subject || '—'}
                </p>
                {status.last_commit?.sha && (
                  <p className="truncate font-mono text-[11px] text-[var(--text-muted)]">
                    {status.last_commit.sha}
                  </p>
                )}
              </div>
            </div>

            {status.pending_total === 0 && status.ahead === 0 ? (
              <div className="flex items-center gap-2 rounded-md border border-[var(--border-color)] bg-[var(--bg-hover)] p-4 text-sm text-[var(--text-primary)]">
                <CheckCircle2 size={16} className="shrink-0 text-[var(--text-secondary)]" />
                {t('dataRepo.allBackedUp')}
              </div>
            ) : (
              <>
                {deletions >= 200 && (
                  <div className="flex items-start gap-2 rounded-md border border-accent-error-border bg-accent-error-10 p-3 text-sm">
                    <AlertCircle size={16} className="mt-0.5 shrink-0 text-accent-error" />
                    <div className="min-w-0">
                      <p className="font-medium text-[var(--text-primary)]">
                        {t('dataRepo.massDeletionTitle', { total: deletions.toLocaleString() })}
                      </p>
                      <p className="mt-1 text-[var(--text-secondary)]">
                        {t('dataRepo.massDeletionBody')}
                      </p>
                    </div>
                  </div>
                )}

                {status.rollup.length > 0 && (
                  <section>
                    <h3 className="mb-2 flex items-baseline gap-2 text-sm font-semibold text-[var(--text-primary)]">
                      {t('dataRepo.byArea')}
                      <span className="text-xs font-normal text-[var(--text-muted)]">
                        {status.rollup.length}
                      </span>
                    </h3>
                    <div className="grid gap-x-7 md:grid-cols-2">
                      {[
                        status.rollup.slice(0, Math.ceil(status.rollup.length / 2)),
                        status.rollup.slice(Math.ceil(status.rollup.length / 2)),
                      ].map((column, i) => (
                        <div key={i}>
                          {column.map((area) => (
                            <div
                              key={area.area}
                              className="grid h-6 grid-cols-[130px_1fr_48px] items-center gap-2.5 text-xs"
                            >
                              <code className="truncate font-mono text-[11px] text-[var(--text-secondary)]" title={area.area}>
                                {area.area}
                              </code>
                              <div className="h-1 overflow-hidden rounded-[3px] bg-[var(--usage-track)]">
                                <div
                                  className="h-full rounded-[3px] bg-[var(--text-muted)]"
                                  style={{
                                    width: `${maxArea ? Math.max(2, (area.count / maxArea) * 100) : 0}%`,
                                  }}
                                />
                              </div>
                              <span className="text-right tabular-nums text-[var(--text-muted)]">
                                {area.count.toLocaleString()}
                              </span>
                            </div>
                          ))}
                        </div>
                      ))}
                    </div>
                  </section>
                )}

                {groups.length > 0 && (
                  <section>
                    <div className="mb-2 flex flex-wrap items-baseline gap-x-2 gap-y-2">
                      <h3 className="flex items-baseline gap-2 text-sm font-semibold text-[var(--text-primary)]">
                        {t('dataRepo.fileList')}
                        <span className="text-xs font-normal text-[var(--text-muted)]">
                          {t('dataRepo.filesGrouped', { total: status.pending_total.toLocaleString() })}
                        </span>
                      </h3>
                      <div className="ui-search-box ml-auto !h-7">
                        <Search size={13} className="ui-search-box-icon" />
                        <input
                          type="text"
                          value={fileQuery}
                          onChange={(e) => setFileQuery(e.target.value)}
                          placeholder={t('dataRepo.searchFiles')}
                          aria-label={t('dataRepo.searchFiles')}
                        />
                        {fileQuery && (
                          <button
                            type="button"
                            className="ui-search-box-clear"
                            onClick={() => setFileQuery('')}
                            aria-label={t('common.clear')}
                          >
                            <X size={13} />
                          </button>
                        )}
                      </div>
                    </div>
                    <div className="space-y-2">
                      {visibleGroups.map((group, i) => {
                        const open = fileQuery ? true : openAreas[group.area] ?? i < GROUPS_OPEN_BY_DEFAULT;
                        const shown = open ? group.rows.slice(0, GROUP_ROWS) : [];
                        const more = group.total - shown.length;
                        const prefix = group.area.endsWith('/') ? group.area.length : 0;
                        return (
                          <div
                            key={group.area}
                            data-area-group={group.area}
                            className="overflow-hidden rounded-[10px] border border-[var(--border-color)]"
                          >
                            <button
                              type="button"
                              onClick={() =>
                                setOpenAreas((prev) => ({ ...prev, [group.area]: !open }))
                              }
                              aria-expanded={open}
                              className="flex w-full items-center gap-2 bg-[var(--bg-hover)] px-3 py-[7px] text-left text-xs"
                            >
                              {open ? (
                                <ChevronDown size={12} className="shrink-0 text-[var(--text-muted)]" />
                              ) : (
                                <ChevronRight size={12} className="shrink-0 text-[var(--text-muted)]" />
                              )}
                              <span className="truncate font-mono font-medium text-[var(--text-primary)]">
                                {group.area}
                              </span>
                              <span className="tabular-nums text-[var(--text-muted)]">
                                {group.total.toLocaleString()}
                              </span>
                              {group.counts && (
                                <span className="ml-auto truncate text-[11px] text-[var(--text-muted)]">
                                  {describeCounts(group.counts)}
                                </span>
                              )}
                            </button>
                            {shown.map((file) => (
                              <div
                                key={`${file.status}:${file.path}`}
                                data-file-row
                                className="flex min-w-0 items-center gap-2.5 border-t border-[var(--border-color)] px-3 py-1"
                              >
                                <span
                                  className={`inline-flex h-[18px] w-[58px] shrink-0 items-center justify-center rounded-full bg-[var(--bg-subtle)] text-[11px] ${
                                    STATUS_STYLES[file.status] ?? STATUS_MUTED
                                  }`}
                                >
                                  {t(`dataRepo.status.${file.status}`)}
                                </span>
                                <code className="min-w-0 flex-1 truncate font-mono text-[11px] text-[var(--text-secondary)]" title={file.path}>
                                  {file.path.slice(prefix) || file.path}
                                </code>
                              </div>
                            ))}
                            {open && more > 0 && (
                              <div className="border-t border-[var(--border-color)] px-3 py-[5px] text-[11px] text-[var(--text-muted)]">
                                {t('dataRepo.moreInArea', {
                                  n: more.toLocaleString(),
                                  area: group.area,
                                })}
                              </div>
                            )}
                          </div>
                        );
                      })}
                      {visibleGroups.length === 0 && (
                        <p className="rounded-[10px] border border-[var(--border-color)] px-3 py-6 text-center text-xs text-[var(--text-muted)]">
                          {t('dataRepo.searchEmpty')}
                        </p>
                      )}
                    </div>
                  </section>
                )}
              </>
            )}
          </>
        )}
        </div>
      </div>

      <SyncDialog
        isOpen={syncDialogOpen}
        onClose={() => setSyncDialogOpen(false)}
        status={status}
        onStarted={handleStarted}
      />
    </div>
  );
}
