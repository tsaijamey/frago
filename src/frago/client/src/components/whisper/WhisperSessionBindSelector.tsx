import { useEffect, useMemo, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Loader2, Plus, X } from 'lucide-react';
import {
  activityTs,
  useWorkbenchSessions,
  type WorkbenchSession,
} from '@/hooks/useWorkbenchSessions';
import {
  isSessionPlaceholderHandle,
  isSessionSuspectStalled,
} from '@/ontology/runtime';
import {
  agentReasonText,
  createSession,
  pickDefaultAgent,
  useAgentClients,
  waitForSession,
} from '@/hooks/useAgentClients';

export type WhisperBindMode = 'none' | 'session';

export interface WhisperSessionBindSelectorProps {
  bindMode: WhisperBindMode;
  sessionId: string;
  onChangeBindMode: (mode: WhisperBindMode) => void;
  onChangeSessionId: (sessionId: string) => void;
  label: string;
  testIdPrefix: 'wh-open' | 'wh-join';
  allowQuickCreate?: boolean;
}

export default function WhisperSessionBindSelector({
  bindMode,
  sessionId,
  onChangeBindMode,
  onChangeSessionId,
  label,
  testIdPrefix,
  allowQuickCreate = true,
}: WhisperSessionBindSelectorProps) {
  const { t } = useTranslation();
  const { sessions, loading: sessionsLoading, reload: reloadSessions } = useWorkbenchSessions();
  const [quickCreateOpen, setQuickCreateOpen] = useState(false);

  const sortedSessions = useMemo<WorkbenchSession[]>(
    () =>
      sessions
        .filter((s) => !isSessionSuspectStalled(s) && !isSessionPlaceholderHandle(s))
        .sort((a, b) => activityTs(b) - activityTs(a))
        .slice(0, 40),
    [sessions]
  );

  // 切到绑定会话且尚未选中时自动预选最近一条会话
  useEffect(() => {
    if (bindMode === 'session' && !sessionId && sortedSessions.length > 0) {
      onChangeSessionId(sortedSessions[0].session_id);
    }
  }, [bindMode, sessionId, sortedSessions, onChangeSessionId]);

  return (
    <div className="wh-field">
      <label>
        <span>{label}</span>
      </label>
      <div className="wh-mode-switch">
        <button
          type="button"
          className={`wh-mode-opt ${bindMode === 'none' ? 'on' : ''}`}
          data-testid={`${testIdPrefix}-bind-none`}
          aria-pressed={bindMode === 'none'}
          onClick={() => {
            onChangeBindMode('none');
            setQuickCreateOpen(false);
          }}
        >
          <b>{t('whisper.bind.noneTitle')}</b>
          <span>{t('whisper.bind.noneDesc')}</span>
        </button>
        <button
          type="button"
          className={`wh-mode-opt ${bindMode === 'session' ? 'on' : ''}`}
          data-testid={`${testIdPrefix}-bind-session`}
          aria-pressed={bindMode === 'session'}
          onClick={() => onChangeBindMode('session')}
        >
          <b>{t('whisper.bind.sessionTitle')}</b>
          <span>{t('whisper.bind.sessionDesc')}</span>
        </button>
      </div>

      {bindMode === 'session' ? (
        <div className="wh-bind-panel">
          {sessionsLoading ? (
            <div className="wh-inline-hint">{t('whisper.common.loading')}</div>
          ) : sortedSessions.length > 0 ? (
            <select
              className="wh-select"
              data-testid={`${testIdPrefix}-session-select`}
              value={sessionId}
              onChange={(e) => onChangeSessionId(e.target.value)}
            >
              {sortedSessions.map((s) => (
                <option key={s.session_id} value={s.session_id}>
                  {s.title || s.session_id}
                  {s.employee_title ? ` · ${s.employee_title}` : ''}
                </option>
              ))}
            </select>
          ) : (
            <div className="wh-inline-hint">{t('whisper.bind.noExistingSessions')}</div>
          )}

          {allowQuickCreate && !quickCreateOpen ? (
            <div className="wh-bind-fresh-row">
              <span>{t('whisper.bind.quickCreateHint')}</span>
              <button
                type="button"
                className="wh-btn"
                data-testid={`${testIdPrefix}-quick-create-btn`}
                onClick={() => setQuickCreateOpen(true)}
              >
                <Plus size={13} strokeWidth={1.6} />
                {t('whisper.bind.quickCreateBtn')}
              </button>
            </div>
          ) : null}

          {allowQuickCreate && quickCreateOpen ? (
            <QuickCreateBindSessionBox
              recentCwd={sortedSessions[0]?.directory || ''}
              onCancel={() => setQuickCreateOpen(false)}
              onCreated={(newSessionId) => {
                onChangeSessionId(newSessionId);
                setQuickCreateOpen(false);
                reloadSessions();
              }}
            />
          ) : null}
        </div>
      ) : null}
    </div>
  );
}

function QuickCreateBindSessionBox({
  recentCwd,
  onCancel,
  onCreated,
}: {
  recentCwd: string;
  onCancel: () => void;
  onCreated: (sessionId: string) => void;
}) {
  const { t } = useTranslation();
  const { agents, fallbackDefault, mainDefault, loading: agentsLoading } = useAgentClients(true);
  const [agent, setAgent] = useState('');
  const [cwd, setCwd] = useState(recentCwd);
  const [opening, setOpening] = useState(() => t('whisper.bind.quickOpeningDefault'));
  const [creating, setCreating] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const abortRef = useRef<AbortController | null>(null);

  useEffect(() => {
    if (agent || agentsLoading || agents.length === 0) return;
    setAgent(pickDefaultAgent(agents, fallbackDefault, mainDefault) ?? '');
  }, [agent, agents, agentsLoading, fallbackDefault, mainDefault]);

  useEffect(() => {
    if (!cwd && recentCwd) setCwd(recentCwd);
  }, [cwd, recentCwd]);

  useEffect(
    () => () => {
      abortRef.current?.abort();
    },
    []
  );

  const handleCreate = async () => {
    if (!agent || !cwd.trim() || !opening.trim() || creating) return;
    setCreating(true);
    setError(null);
    const controller = new AbortController();
    abortRef.current = controller;
    try {
      const pending = await createSession({
        agent,
        cwd: cwd.trim(),
        text: opening.trim(),
      });
      let sid = pending.session_id;
      if (!sid) {
        sid = await waitForSession(pending.handle, { signal: controller.signal });
      }
      onCreated(sid);
    } catch (err) {
      if (!controller.signal.aborted) {
        setError(err instanceof Error ? err.message : String(err));
      }
    } finally {
      abortRef.current = null;
      setCreating(false);
    }
  };

  return (
    <div className="wh-quick-create-box" data-testid="wh-quick-create-box">
      <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between' }}>
        <b style={{ fontSize: 12 }}>{t('whisper.bind.quickCreateTitle')}</b>
        <button
          type="button"
          className="wh-btn wh-btn--icon wh-btn--ghost"
          aria-label={t('whisper.common.cancel')}
          onClick={() => {
            abortRef.current?.abort();
            onCancel();
          }}
        >
          <X size={13} strokeWidth={1.6} />
        </button>
      </div>

      <div className="wh-agent-chips">
        {agents.map((a) => (
          <button
            key={a.agent_type}
            type="button"
            disabled={!a.selectable || creating}
            title={agentReasonText(a.reason) ?? undefined}
            className={`wh-ttl-pill ${agent === a.agent_type ? 'on' : ''}`}
            onClick={() => setAgent(a.agent_type)}
          >
            {a.display_name}
          </button>
        ))}
      </div>

      <input
        type="text"
        className="wh-input wh-mono"
        placeholder={t('whisper.bind.quickCwdPlaceholder')}
        value={cwd}
        disabled={creating}
        onChange={(e) => setCwd(e.target.value)}
      />

      <textarea
        rows={2}
        className="wh-textarea"
        placeholder={t('whisper.bind.quickOpeningPlaceholder')}
        value={opening}
        disabled={creating}
        onChange={(e) => setOpening(e.target.value)}
      />

      {error ? <div className="wh-inline-err">{error}</div> : null}

      <div style={{ display: 'flex', justifyContent: 'flex-end', gap: 6 }}>
        <button type="button" className="wh-btn" onClick={onCancel} disabled={creating}>
          {t('whisper.common.cancel')}
        </button>
        <button
          type="button"
          className="wh-btn wh-btn--primary"
          disabled={!agent || !cwd.trim() || !opening.trim() || creating}
          onClick={() => void handleCreate()}
        >
          {creating ? <Loader2 size={13} className="cs-spin" /> : <Plus size={13} />}
          {creating ? t('whisper.bind.quickCreating') : t('whisper.bind.quickCreateConfirm')}
        </button>
      </div>
    </div>
  );
}
