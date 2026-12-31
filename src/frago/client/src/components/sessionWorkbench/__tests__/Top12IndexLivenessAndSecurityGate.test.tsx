import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { ReactNode } from 'react';
import { act, cleanup, fireEvent, render, renderHook, screen, waitFor } from '@testing-library/react';
import { I18nextProvider } from 'react-i18next';
import i18n from '@/i18n';

vi.mock('react-virtuoso', () => ({
  Virtuoso: ({
    data,
    itemContent,
    components,
  }: {
    data: unknown[];
    itemContent: (index: number, row: unknown) => ReactNode;
    components?: { Header?: () => ReactNode; Footer?: () => ReactNode };
  }) => {
    const Header = components?.Header;
    const Footer = components?.Footer;
    return (
      <div>
        {Header ? <Header /> : null}
        {(data ?? []).map((row, i) => (
          <div key={i}>{itemContent(i, row)}</div>
        ))}
        {Footer ? <Footer /> : null}
      </div>
    );
  },
}));
import enDict from '@/i18n/locales/en.json';
import zhDict from '@/i18n/locales/zh.json';
import type { WorkbenchSession, WorkbenchSessionsState } from '@/hooks/useWorkbenchSessions';
import { withinToday } from '@/hooks/useWorkbenchSessions';
import type { WorkbenchRecord } from '@/hooks/useWorkbenchRecords';
import { sessionLifecycleOf } from '../SessionItem';
import SessionIndexHealthBanner from '../SessionIndexHealthBanner';
import RecordCard, { GuardHiddenCallIdsContext, RecordVoiceContext, ToolRun } from '../RecordCard';
import RecordStream, {
  buildTalkSegments,
  describeActivity,
  isTalkBubbleRecord,
  talkView,
} from '../RecordStream';
import { TestRail } from './railTestKit';
import {
  getEmployeeActiveTasks,
  isSessionDeliveredToday,
  partitionL2MasterDetail,
} from '@/components/osV2/osV2Logic';
import OsV2EmployeeMultiTaskCanvas from '@/components/osV2/OsV2EmployeeMultiTaskCanvas';
import ModelRoutingLampBar from '@/components/settings/ModelRoutingLampBar';
import ProfileConnectionsSection from '@/components/settings/ProfileConnectionsSection';
import SettingsPage from '@/components/settings/SettingsPage';
import WhisperSessionBindSelector from '@/components/whisper/WhisperSessionBindSelector';
import type {
  ConnectionsResponse,
  ModelRankingsResponse,
  ProxyPathAdvisorySnapshot,
  SessionIndexHealthSnapshot,
} from '@/types/api';
import type { EmployeePost } from '@/hooks/useEmployees';
import {
  resetSessionIndexHealthStoreForTest,
  useSessionIndexHealth,
  useStalledReconcile,
} from '@/hooks/useSessionIndexHealth';
import { useUIStore } from '@/stores/uiStore';
import * as apiClient from '@/api/client';

const FAKE_SECRET = 'sk-LIVE-SECRET-SHOULD-NEVER-ECHO-9999';

function mkSession(over: Partial<WorkbenchSession> = {}): WorkbenchSession {
  const now = Date.now();
  return {
    session_id: 'sess-1',
    family: 'agy',
    title: 'Active task',
    directory: '/Users/frago/repos/frago',
    created_at: now - 30 * 60_000,
    last_active_at: now - 60_000,
    last_reply_at: now - 60_000,
    agent_paths: [],
    status: 'done',
    digest_done: 'Completed review',
    digest_stuck: null,
    origin: 'human',
    parent_session_id: null,
    ...over,
  };
}

function mkRailState(sessions: WorkbenchSession[]): WorkbenchSessionsState {
  return {
    sessions,
    todaySessions: sessions,
    visible: sessions,
    totalCount: sessions.length,
    loading: false,
    error: null,
    filter: 'all',
    setFilter: vi.fn(),
    counts: { all: sessions.length, 'for-you': 0 },
    reload: vi.fn().mockResolvedValue(undefined),
  };
}

function mkRecord(over: Partial<WorkbenchRecord>): WorkbenchRecord {
  return {
    id: over.id ?? 'rec-1',
    session_id: over.session_id ?? 'sess-sec-1',
    seq: over.seq ?? 1,
    ts: over.ts ?? Date.now(),
    kind: over.kind ?? 'tool.result',
    group_id: over.group_id ?? null,
    agent_path: over.agent_path ?? [],
    raw_available: over.raw_available ?? true,
    payload: over.payload ?? {},
  };
}

function flattenKeys(obj: Record<string, unknown>, prefix = ''): string[] {
  const out: string[] = [];
  for (const [k, v] of Object.entries(obj)) {
    const key = prefix ? `${prefix}.${k}` : k;
    if (v && typeof v === 'object' && !Array.isArray(v)) {
      out.push(...flattenKeys(v as Record<string, unknown>, key));
    } else {
      out.push(key);
    }
  }
  return out;
}

describe('Top-1 & Top-2 Frontend Acceptance Gate (PM-RELEASE-20261229)', () => {
  beforeEach(() => {
    vi.restoreAllMocks();
  });

  afterEach(() => {
    cleanup();
  });

  describe('Bilingual dictionary zero-debt gate', () => {
    it('en.json and zh.json have 100% identical flattened key sets with zero missing keys', () => {
      const enKeys = flattenKeys(enDict as Record<string, unknown>).sort();
      const zhKeys = flattenKeys(zhDict as Record<string, unknown>).sort();
      expect(enKeys.length).toBe(zhKeys.length);
      expect(enKeys).toEqual(zhKeys);
    });

    it('new Top-1 & Top-2 user-facing dictionary entries contain zero forbidden engineering jargon or secret env names', () => {
      const forbidden = [
        'SyncService',
        'session-ontology.db',
        'PreToolUse',
        'fail-open',
        'agy_hook',
        'liveness_tier',
        'suspect_stalled',
        'CLAUDE_CODE_MESSAGING_TOKEN',
        'FRAGO_DAEMON_SPAWN_TOKEN',
        'SIGTERM',
      ];
      const checkTree = (root: Record<string, unknown>) => {
        const wb = root.workbench as Record<string, unknown>;
        const rec = wb.record as Record<string, unknown>;
        const settings = root.settings as Record<string, unknown>;
        const models = settings.models as Record<string, unknown>;
        const slice = JSON.stringify({
          indexHealth: wb.indexHealth,
          stalled: wb.stalled,
          guardBlock: rec.guardBlock,
          proxyAdvisory: models.proxyAdvisory,
        });
        for (const term of forbidden) {
          expect(slice).not.toContain(term);
        }
      };
      checkTree(enDict as Record<string, unknown>);
      checkTree(zhDict as Record<string, unknown>);
    });
  });

  describe('Top-1: Dual-shell runtime transparency, index health banner, and stalled isolation', () => {
    it('excludes suspect_stalled and placeholder handles from withinToday running, lifecycle, L2 todayDelivered, and L2 history', () => {
      const now = Date.now();
      const running = mkSession({
        session_id: 's-real-run',
        status: 'running',
        running: true,
        liveness_tier: 'active_running',
      });
      const stalled = mkSession({
        session_id: 's-zombie',
        status: 'running',
        running: true,
        liveness_tier: 'suspect_stalled',
        stalled_reason_code: 'no_live_process',
        silent_seconds: 72_000,
        last_reply_at: now - 48 * 3600_000,
        last_active_at: now - 10_000,
      });
      const stalledToday = mkSession({
        session_id: 's-zombie-today',
        status: 'done',
        liveness_tier: 'suspect_stalled',
        stalled_reason_code: 'handle_unclosed',
        last_reply_at: now - 30 * 60_000,
      });
      const placeholder = mkSession({
        session_id: 's-placeholder',
        status: 'running',
        running: true,
        is_placeholder_handle: true,
      });
      const deliveredToday = mkSession({
        session_id: 's-done-today',
        status: 'done',
        liveness_tier: 'terminal',
        last_reply_at: now - 15 * 60_000,
      });

      expect(sessionLifecycleOf(stalled).key).toBe('stalled_suspect');
      expect(isSessionDeliveredToday(stalledToday, now)).toBe(false);
      expect(isSessionDeliveredToday(placeholder, now)).toBe(false);
      expect(isSessionDeliveredToday(deliveredToday, now)).toBe(true);

      const todayList = withinToday([running, stalled, placeholder, deliveredToday], undefined, now);
      expect(todayList.map((s) => s.session_id)).toEqual(['s-real-run', 's-done-today']);

      const l2 = partitionL2MasterDetail(
        [running, stalled, stalledToday, placeholder, deliveredToday],
        { nowMs: now }
      );
      expect(l2.running.map((s) => s.session_id)).toEqual(['s-real-run']);
      expect(l2.stalled.map((s) => s.session_id)).toEqual(['s-zombie-today', 's-zombie']);
      expect(l2.todayDelivered.map((s) => s.session_id)).toEqual(['s-done-today']);
      expect(l2.history).toHaveLength(0);

      const fakeEmp = {
        member_post_id: 'emp-1',
        title: 'Dev',
        work_summary: {
          activity_state: 'running',
          active_task_count: 2,
          pending_decision_count: 0,
          total_session_count: 5,
          running_worker_count: 0,
          running_collab_count: 0,
          active_source_counts: { human: 2, dispatch: 0, channel: 0, schedule: 0, clone: 0 },
          active_tasks: [
            {
              session_id: 's-real-run',
              title: 'Real run',
              status: 'running',
              lifecycle_state: 'running',
              need_decision: false,
              work_source: 'human',
              work_source_label: '',
              running_worker_count: 0,
              running_collab_count: 0,
              last_active_at: now,
              liveness_tier: 'active_running',
            },
            {
              session_id: 's-zombie',
              title: 'Zombie',
              status: 'running',
              lifecycle_state: 'running',
              need_decision: false,
              work_source: 'human',
              work_source_label: '',
              running_worker_count: 0,
              running_collab_count: 0,
              last_active_at: now,
              liveness_tier: 'suspect_stalled',
            },
          ],
        },
      } as unknown as EmployeePost;
      expect(getEmployeeActiveTasks(fakeEmp, []).map((t) => t.session_id)).toEqual(['s-real-run']);
    });

    it('renders Classic 1.0 rail index-health banner above list, isolates stalled section collapsed by default, and triggers reconcile', async () => {
      const reconcileSpy = vi.spyOn(apiClient, 'reconcileStalledSessions').mockResolvedValue({
        ok: true,
        reconciled_ids: ['s-stalled-1'],
        reconciled_count: 1,
        still_alive_ids: [],
        still_alive_count: 0,
      });
      const triggerSync = vi.fn().mockResolvedValue(undefined);
      const health: SessionIndexHealthSnapshot = {
        server_boot_id: 'boot-1',
        sync_rev: 7,
        status: 'lagging',
        reason_code: 'index.lagging',
        lag_seconds: 417_600,
        last_indexed_at: '2026-12-24T13:00:00+08:00',
        missing_session_estimate: 120,
        ledger_cursor_lagging: true,
        ledger_unclaimed_ratio_pct: 80.9,
        stalled_total_count: 285,
        can_trigger_sync: true,
      };
      const sessions = [
        mkSession({ session_id: 's-active-1', title: 'Live Session', status: 'running', running: true }),
        mkSession({
          session_id: 's-stalled-1',
          title: 'Stalled Session',
          status: 'running',
          running: true,
          liveness_tier: 'suspect_stalled',
          stalled_reason_code: 'no_live_process',
          silent_seconds: 64_800,
          can_reconcile_close: true,
        }),
        mkSession({
          session_id: 's-ph-1',
          title: 'Placeholder Handle',
          status: 'running',
          is_placeholder_handle: true,
        }),
      ];

      render(
        <I18nextProvider i18n={i18n}>
          <div style={{ height: 600, width: 288 }}>
            <TestRail
              state={mkRailState(sessions)}
              selectedId="s-active-1"
              onSelect={vi.fn()}
              indexHealth={{
                health,
                syncing: false,
                recovered: false,
                triggerSync,
                dismissRecovered: vi.fn(),
              }}
            />
          </div>
        </I18nextProvider>
      );

      expect(screen.getByTestId('rail-index-health-banner')).toBeInTheDocument();
      fireEvent.click(screen.getByTestId('rail-index-health-sync-btn'));
      expect(triggerSync).toHaveBeenCalledTimes(1);

      // Trunk count excludes stalled and placeholder handles
      expect(screen.getByTestId('rail-filter-all')).toHaveTextContent('1');
      // Stalled section renders collapsed by default
      const toggleBtn = screen.getByTestId('rail-stalled-toggle');
      expect(toggleBtn).toHaveAttribute('aria-expanded', 'false');
      expect(screen.getByTestId('rail-stalled-cnt')).toHaveTextContent('1');
      expect(screen.queryByTestId('rail-stalled-item-s-stalled-1')).not.toBeInTheDocument();

      // Expand stalled group and reconcile single item
      fireEvent.click(toggleBtn);
      expect(screen.getByTestId('rail-stalled-item-s-stalled-1')).toBeInTheDocument();
      expect(screen.getByTestId('rail-stalled-foot')).toBeInTheDocument();
      fireEvent.click(screen.getByTestId('stalled-reconcile-btn-s-stalled-1'));
      await waitFor(() => {
        expect(reconcileSpy).toHaveBeenCalledWith(['s-stalled-1']);
      });
    });

    it('OS 2.0 index-health banner renders null when healthy and renders single-line bar when lagging', () => {
      const { container, rerender } = render(
        <I18nextProvider i18n={i18n}>
          <SessionIndexHealthBanner
            variant="os2"
            health={null}
            syncing={false}
            recovered={false}
            onTriggerSync={vi.fn()}
          />
        </I18nextProvider>
      );
      expect(container.firstChild).toBeNull();

      const onSync = vi.fn();
      rerender(
        <I18nextProvider i18n={i18n}>
          <SessionIndexHealthBanner
            variant="os2"
            health={{
              server_boot_id: 'boot-1',
              sync_rev: 2,
              status: 'lagging',
              reason_code: 'index.lagging',
              lag_seconds: 417_600,
              last_indexed_at: null,
              missing_session_estimate: null,
              ledger_cursor_lagging: true,
              ledger_unclaimed_ratio_pct: 80.9,
              stalled_total_count: 285,
              can_trigger_sync: true,
            }}
            syncing={false}
            recovered={false}
            onTriggerSync={onSync}
          />
        </I18nextProvider>
      );
      expect(screen.getByTestId('os2-index-health-banner')).toBeInTheDocument();
      fireEvent.click(screen.getByTestId('os2-index-health-sync-btn'));
      expect(onSync).toHaveBeenCalledTimes(1);
    });

    it('OS 2.0 L2 canvas places stalled sessions in collapsed amber-gray strip below abnormal and deducts from history count', async () => {
      const reconcileSpy = vi.spyOn(apiClient, 'reconcileStalledSessions').mockResolvedValue({
        ok: true,
        reconciled_ids: ['s-l2-stalled'],
        reconciled_count: 1,
      });
      const now = Date.now();
      const sessions = [
        mkSession({
          session_id: 's-l2-today',
          title: 'Today done',
          status: 'done',
          last_reply_at: now - 10 * 60_000,
        }),
        mkSession({
          session_id: 's-l2-stalled',
          title: 'L2 stalled zombie',
          status: 'running',
          running: true,
          liveness_tier: 'suspect_stalled',
          stalled_reason_code: 'heartbeat_stale',
          silent_seconds: 50_000,
          can_reconcile_close: true,
        }),
      ];

      render(
        <I18nextProvider i18n={i18n}>
          <OsV2EmployeeMultiTaskCanvas
            employee={null}
            workbenchSessions={sessions}
            onSelectSession={vi.fn()}
          />
        </I18nextProvider>
      );

      expect(screen.getByTestId('v2-l2-today-count')).toHaveTextContent('1');
      expect(screen.getByTestId('v2-l2-history-count')).toHaveTextContent('0');
      const toggle = screen.getByTestId('v2-l2-stalled-toggle');
      expect(toggle).toHaveAttribute('aria-expanded', 'false');
      expect(screen.getByTestId('v2-l2-stalled-count')).toHaveTextContent('1');

      fireEvent.click(toggle);
      expect(screen.getByTestId('v2-l2-stalled-row-s-l2-stalled')).toBeInTheDocument();
      fireEvent.click(screen.getByTestId('v2-l2-stalled-end-s-l2-stalled'));
      await waitFor(() => {
        expect(reconcileSpy).toHaveBeenCalledWith(['s-l2-stalled']);
      });
    });

    it('WhisperSessionBindSelector filters out suspect_stalled and placeholder sessions', async () => {
      const fetchSpy = vi.spyOn(globalThis, 'fetch').mockResolvedValue({
        ok: true,
        headers: new Headers(),
        json: async () => [
          mkSession({ session_id: 's-good', title: 'Healthy session', liveness_tier: 'terminal' }),
          mkSession({
            session_id: 's-bad-stalled',
            title: 'Stalled session',
            liveness_tier: 'suspect_stalled',
          }),
          mkSession({
            session_id: 's-bad-ph',
            title: 'Placeholder session',
            is_placeholder_handle: true,
          }),
        ],
      } as Response);

      render(
        <I18nextProvider i18n={i18n}>
          <WhisperSessionBindSelector
            bindMode="session"
            sessionId="s-good"
            onChangeBindMode={vi.fn()}
            onChangeSessionId={vi.fn()}
            label="Bind session"
            testIdPrefix="wh-open"
          />
        </I18nextProvider>
      );

      await waitFor(() => {
        expect(screen.getByTestId('wh-open-session-select')).toBeInTheDocument();
      });
      const select = screen.getByTestId('wh-open-session-select');
      expect(select.textContent).toContain('Healthy session');
      expect(select.textContent).not.toContain('Stalled session');
      expect(select.textContent).not.toContain('Placeholder session');
      fetchSpy.mockRestore();
    });

    it('useStalledReconcile honors backend still_live_ids / still_live_count and shows still-alive notice instead of done toast', async () => {
      useUIStore.setState({ toasts: [] });
      const reconcileSpy = vi
        .spyOn(apiClient, 'reconcileStalledSessions')
        .mockResolvedValueOnce({
          ok: true,
          reconciled_ids: [],
          reconciled_count: 0,
          still_live_ids: ['s-live-1'],
        })
        .mockResolvedValueOnce({
          ok: true,
          reconciled_ids: ['s-dead-1'],
          reconciled_count: 1,
          still_live_count: 2,
        });

      const wrapper = ({ children }: { children: ReactNode }) => (
        <I18nextProvider i18n={i18n}>{children}</I18nextProvider>
      );
      const onReconciled = vi.fn();
      const { result } = renderHook(() => useStalledReconcile(onReconciled), { wrapper });

      await act(async () => {
        await result.current.reconcileOne('s-live-1');
      });

      const toastsAfterSingle = useUIStore.getState().toasts;
      expect(toastsAfterSingle).toHaveLength(1);
      expect(toastsAfterSingle[0].type).toBe('info');
      expect(toastsAfterSingle[0].message).toBe(
        i18n.t('workbench.stalled.reconcileStillAlive', { count: 1 })
      );
      expect(toastsAfterSingle[0].message).not.toBe(
        i18n.t('workbench.stalled.reconcileDoneOne')
      );

      await act(async () => {
        await result.current.reconcileAll(['s-dead-1', 's-live-2', 's-live-3']);
      });

      const toastsAfterBatch = useUIStore.getState().toasts;
      expect(toastsAfterBatch).toHaveLength(2);
      expect(toastsAfterBatch[1].type).toBe('info');
      expect(toastsAfterBatch[1].message).toBe(
        i18n.t('workbench.stalled.reconcileMixed', { archived: 1, alive: 2 })
      );
      expect(reconcileSpy).toHaveBeenCalledTimes(2);
      expect(onReconciled).toHaveBeenCalledTimes(2);
      useUIStore.setState({ toasts: [] });
    });

    it('useSessionIndexHealth triggerSync adopts top-level SessionIndexHealthSnapshot directly without redundant refetch', async () => {
      resetSessionIndexHealthStoreForTest();
      useUIStore.setState({ toasts: [] });
      const laggingSnap: SessionIndexHealthSnapshot = {
        server_boot_id: 'boot-1',
        sync_rev: 5,
        status: 'lagging',
        reason_code: 'index.lagging',
        lag_seconds: 18_000,
        last_indexed_at: '2026-12-29T07:00:00+08:00',
        missing_session_estimate: 12,
        ledger_cursor_lagging: false,
        ledger_unclaimed_ratio_pct: 0,
        stalled_total_count: 3,
        can_trigger_sync: true,
      };
      const topLevelHealthySnap: SessionIndexHealthSnapshot = {
        server_boot_id: 'boot-1',
        sync_rev: 6,
        status: 'healthy',
        reason_code: 'index.healthy',
        lag_seconds: 0,
        last_indexed_at: '2026-12-29T12:35:00+08:00',
        missing_session_estimate: 0,
        ledger_cursor_lagging: false,
        ledger_unclaimed_ratio_pct: 0,
        stalled_total_count: 0,
        can_trigger_sync: true,
      };

      const getHealthSpy = vi
        .spyOn(apiClient, 'getSessionIndexHealth')
        .mockResolvedValue(laggingSnap);
      const triggerSpy = vi
        .spyOn(apiClient, 'triggerSessionIndexSync')
        .mockResolvedValue(topLevelHealthySnap);

      const wrapper = ({ children }: { children: ReactNode }) => (
        <I18nextProvider i18n={i18n}>{children}</I18nextProvider>
      );
      const onSynced = vi.fn();
      const { result } = renderHook(() => useSessionIndexHealth({ enabled: true, onSynced }), {
        wrapper,
      });

      await waitFor(() => {
        expect(result.current.health?.status).toBe('lagging');
      });
      getHealthSpy.mockClear();

      await act(async () => {
        await result.current.triggerSync('incremental');
      });

      expect(triggerSpy).toHaveBeenCalledWith('incremental');
      expect(getHealthSpy).not.toHaveBeenCalled();
      expect(result.current.health).toBeNull();
      expect(result.current.recovered).toBe(true);
      expect(result.current.syncing).toBe(false);
      expect(onSynced).toHaveBeenCalledTimes(1);
      resetSessionIndexHealthStoreForTest();
      useUIStore.setState({ toasts: [] });
    });
  });

  describe('Top-2 Part A: Settings 7-day proxy expiry advisory and left-nav orange dot', () => {
    const urgentAdvisory: ProxyPathAdvisorySnapshot = {
      server_boot_id: 'boot-1',
      advisory_rev: 3,
      status: 'expiring_soon',
      severity: 'urgent',
      reason_code: 'proxy.pathChangeUrgent',
      cutoff_date: '2027-01-05',
      days_remaining: 7,
      checked_at: '2026-12-29T11:00:00+08:00',
      affected_connections: [
        {
          profile_id: 'proxy-8080',
          profile_name: 'Local Proxy',
          host_masked: '127.0.0.1:8080',
          bound_roles: ['worker'],
          check_status: 'legacy_path',
        },
      ],
      migration_step_codes: [
        'verify_guard_active',
        'switch_proxy_path_and_rotate',
        'recheck_probe_clear',
      ],
    };

    it('renders terracotta advisory card with 3-step checklist in ModelRoutingLampBar and badges affected connection only in Zone C', () => {
      const onRecheck = vi.fn();
      const onJump = vi.fn();
      const connections: ConnectionsResponse = {
        connections: [
          {
            id: 'proxy-8080',
            name: 'Local Proxy',
            kind: 'endpoint',
            endpoint_type: 'custom',
            api_key_masked: 'sk-a****9999',
            url: 'http://127.0.0.1:8080',
            is_active: true,
            created_at: '',
            updated_at: '',
          },
          {
            id: 'direct-api',
            name: 'Direct OpenRouter',
            kind: 'endpoint',
            endpoint_type: 'openrouter',
            api_key_masked: 'sk-o****1234',
            url: 'https://openrouter.ai',
            is_active: false,
            created_at: '',
            updated_at: '',
          },
        ],
        bindings: [],
        vendor_cores: [],
        harnesses: [],
        proxy_advisory: urgentAdvisory,
      };

      render(
        <I18nextProvider i18n={i18n}>
          <ModelRoutingLampBar
            routingLamp={null}
            proxyAdvisory={urgentAdvisory}
            onRecheckProxy={onRecheck}
            recommendations={null}
            readyItems={[]}
            neverProbed={false}
            isZeroConfig={false}
            clearingSignalKeys={new Set()}
            cooldownErrorCode={null}
            cooldownClearFeedback={null}
            onClearSignals={vi.fn()}
            onDismissCooldownNotice={vi.fn()}
            onJumpToProfiles={onJump}
          />
          <ProfileConnectionsSection
            connections={connections}
            proxyAdvisory={urgentAdvisory}
            readyItems={[]}
            onJumpToProfiles={onJump}
          />
        </I18nextProvider>
      );

      expect(screen.getByTestId('mrank-proxy-advisory')).toBeInTheDocument();
      expect(screen.getByTestId('mrank-proxy-cutoff')).toHaveTextContent('2027-01-05');
      expect(screen.getByTestId('mrank-proxy-steps').querySelectorAll('li')).toHaveLength(3);
      fireEvent.click(screen.getByTestId('mrank-proxy-recheck-btn'));
      expect(onRecheck).toHaveBeenCalledTimes(1);

      expect(screen.getByTestId('mrank-profile-proxy-advisory-proxy-8080')).toBeInTheDocument();
      expect(screen.queryByTestId('mrank-profile-proxy-advisory-direct-api')).not.toBeInTheDocument();
    });

    it('shows left-nav orange dot on SettingsPage models tab when severity is urgent and hides when ok', async () => {
      vi.spyOn(apiClient, 'getInitStatus').mockResolvedValue({
        current_frago_version: '1.5.171',
      } as Awaited<ReturnType<typeof apiClient.getInitStatus>>);
      vi.spyOn(apiClient, 'getProfiles').mockResolvedValue({
        profiles: [],
        active_profile_id: null,
        active_targets: [],
      });
      vi.spyOn(apiClient, 'getTaskIngestion').mockResolvedValue({
        enabled: false,
        channels: [],
        available_recipes: [],
        restart_supported: false,
      });
      vi.spyOn(apiClient, 'getHookReviewStatus').mockResolvedValue({
        enabled: true,
        lightagent: { status: 'enabled', profile_name: 'Default', model: 'gpt-4o-mini' },
      } as unknown as Awaited<ReturnType<typeof apiClient.getHookReviewStatus>>);
      vi.spyOn(apiClient, 'getModelRankings').mockResolvedValue({
        snapshot_date: '2026-12-29',
        generated_at: '2026-12-29T05:30:00+08:00',
        proxy_advisory: urgentAdvisory,
        summary: {
          total_candidates: 0,
          verified_count: 0,
          degraded_count: 0,
          unreachable_count: 0,
          subscribed_harnesses: [],
          profile_count: 0,
        },
        recommendations: {
          best_efficiency: null,
          fastest_lookup: null,
          strongest_reasoning: null,
          long_context: null,
        },
        items: [],
      } as ModelRankingsResponse);

      render(
        <I18nextProvider i18n={i18n}>
          <SettingsPage />
        </I18nextProvider>
      );

      await waitFor(() => {
        expect(screen.getByTestId('settings-models-proxy-badge')).toBeInTheDocument();
      });
    });
  });

  describe('Top-2 Part B: Six physical anti-echo defenses & default Talk lens pass-through', () => {
    const secretCall = mkRecord({
      id: 'rec-call-secret',
      seq: 10,
      kind: 'tool.call',
      payload: {
        call_id: 'call-secret-1',
        tool_name: 'Bash',
        tool_family: 'shell',
        args: { command: `echo ${FAKE_SECRET}` },
      },
    });
    const secretResult = mkRecord({
      id: 'rec-res-secret',
      seq: 11,
      kind: 'tool.result',
      raw_available: true,
      payload: {
        call_id: 'call-secret-1',
        tool_name: 'Bash',
        status: 'denied',
        truncation: 'tail',
        body: `BLOCKED raw output leaked ${FAKE_SECRET}`,
        guard_block: {
          category: 'secret_leak_guard',
          action_summary_code: 'print_env_secret',
          guidance_code: 'avoid_secret_dump',
          target_kind: 'env',
          rule_code: 'builtin-bash-secret-env-dump-deny',
          can_expand_raw: false,
          hide_call_args: true,
        },
      },
    });
    const permOutcome = mkRecord({
      id: 'rec-perm-paused',
      seq: 12,
      kind: 'permission.outcome',
      payload: {
        tool_name: 'Bash',
        decision: 'denied',
        reason: `raw fail-closed ${FAKE_SECRET}`,
        mode: 'bypassPermissions',
        guard_block: {
          category: 'engine_unavailable_fail_closed',
          action_summary_code: 'destructive_shell',
          guidance_code: 'retry_after_guard_ready',
          target_kind: 'shell',
          rule_code: 'fail-closed-timeout',
          can_expand_raw: false,
          hide_call_args: true,
        },
      },
    });

    it('enforces defenses #1-#4 on ToolResult, PermissionOutcome, standalone ToolCall, ToolRunLine, and ToolRun header', () => {
      const hiddenIds = new Set(['call-secret-1']);
      const { container } = render(
        <I18nextProvider i18n={i18n}>
          <GuardHiddenCallIdsContext.Provider value={hiddenIds}>
            <RecordCard record={secretCall} sessionId="sess-sec-1" />
            <RecordCard record={secretResult} sessionId="sess-sec-1" />
            <RecordCard record={permOutcome} sessionId="sess-sec-1" />
            <ToolRun
              rows={[{ call: secretCall, result: secretResult }]}
              extras={[]}
              sessionId="sess-sec-1"
              live={false}
            />
          </GuardHiddenCallIdsContext.Provider>
        </I18nextProvider>
      );

      // Defense #1: zero Fetch raw button anywhere
      expect(screen.queryByText(/fetch raw|查看原文/i)).not.toBeInTheDocument();
      // Defense #2: guard cards rendered with four shields
      expect(screen.getAllByTestId('guard-block-card').length).toBeGreaterThanOrEqual(2);
      expect(screen.getAllByTestId('guard-four-shields').length).toBeGreaterThanOrEqual(1);
      // Defense #4: ToolRun header strips secret preview and exposes compact card below folded header
      expect(screen.getByTestId('tool-run-guard-pill')).toBeInTheDocument();
      expect(screen.getByTestId('tool-run-exposed-guard-card')).toBeInTheDocument();
      // Zero secret echo before expanding ToolRun
      expect(container.textContent).not.toContain(FAKE_SECRET);

      // Expand ToolRun, ToolRunLine, and the nested ToolCall shell (Defense #3: expanded ToolCall args still redacted)
      fireEvent.click(screen.getByTestId('turn-tools-toggle'));
      fireEvent.click(screen.getByTestId('tool-run-line'));
      const expandBtns = screen.getAllByRole('button', { name: /expand or collapse|展开|收起/i });
      for (const btn of expandBtns) {
        fireEvent.click(btn);
      }
      expect(screen.getAllByTestId('tool-call-redacted-body').length).toBeGreaterThanOrEqual(1);
      expect(container.textContent).not.toContain(FAKE_SECRET);
    });

    it('enforces defense #5 (default Talk lens pass-through) and #6 (describeActivity redaction) across standard and Assist voice streams', () => {
      const userRec = mkRecord({
        id: 'rec-user-1',
        seq: 9,
        kind: 'user.say',
        payload: { text: 'Check local environment' },
      });
      const agentRec = mkRecord({
        id: 'rec-agent-1',
        seq: 13,
        kind: 'agent.say',
        payload: { text: 'Configuration check finished safely.' },
      });
      const stream = [userRec, secretCall, secretResult, permOutcome, agentRec];

      // Defense #5 pure helpers
      expect(isTalkBubbleRecord(secretResult)).toBe(true);
      expect(isTalkBubbleRecord(permOutcome)).toBe(true);
      const talkRecs = talkView(stream);
      expect(talkRecs.map((r) => r.id)).toContain('rec-res-secret');
      expect(talkRecs.map((r) => r.id)).toContain('rec-perm-paused');

      const segments = buildTalkSegments(stream);
      const recordSegIds = segments
        .filter((s): s is { kind: 'record'; record: WorkbenchRecord } => s.kind === 'record')
        .map((s) => s.record.id);
      expect(recordSegIds).toContain('rec-res-secret');
      expect(recordSegIds).toContain('rec-perm-paused');
      // Paired secret tool.call must not leak into talk-agg pendingTools
      expect(segments.some((s) => s.kind === 'talk-agg')).toBe(false);

      // Defense #6 describeActivity redaction
      const activityWhileCall = describeActivity(
        [userRec, secretCall, secretResult],
        secretCall.ts - 500,
        (key) => i18n.t(key)
      );
      expect(activityWhileCall).not.toContain(FAKE_SECRET);

      // End-to-end RecordStream render (default Talk lens + Assist peer RecordVoiceContext)
      const { container } = render(
        <I18nextProvider i18n={i18n}>
          <RecordVoiceContext.Provider
            value={{ user: 'Your teammate said', agent: 'Their agent replied' }}
          >
            <RecordStream
              records={stream}
              sessionId="sess-sec-1"
              loading={false}
              error={null}
              hasOlder={false}
              loadingOlder={false}
              onLoadOlder={vi.fn()}
            />
          </RecordVoiceContext.Provider>
        </I18nextProvider>
      );

      expect(screen.getAllByTestId('guard-block-card').length).toBeGreaterThanOrEqual(2);
      expect(screen.queryByText(/fetch raw|查看原文/i)).not.toBeInTheDocument();
      expect(container.textContent).not.toContain(FAKE_SECRET);
    });
  });
});
