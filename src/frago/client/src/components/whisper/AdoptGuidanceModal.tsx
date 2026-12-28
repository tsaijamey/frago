import { useEffect, useMemo, useState } from 'react';
import { createPortal } from 'react-dom';
import { useTranslation } from 'react-i18next';
import { AlertTriangle, Bot, Loader2, Send, Shield, X } from 'lucide-react';
import { activityTs, type WorkbenchSession } from '@/hooks/useWorkbenchSessions';
import type { EmployeePost } from '@/hooks/useEmployees';
import type { FriendAdoptGuidancePayload } from '@/api/whisper';
import { resolveWhisperErrorText } from './whisperUtils';

export interface AdoptGuidanceDraft {
  channelId: string;
  msgSeq: number;
  fromName: string;
  initialText: string;
}

export interface AdoptGuidanceModalProps {
  draft: AdoptGuidanceDraft | null;
  sessions: WorkbenchSession[];
  employees: EmployeePost[];
  submitting: boolean;
  onClose: () => void;
  onSubmit: (
    channelId: string,
    payload: FriendAdoptGuidancePayload,
    targetDisplayName: string
  ) => Promise<void>;
}

export default function AdoptGuidanceModal({
  draft,
  sessions,
  employees,
  submitting,
  onClose,
  onSubmit,
}: AdoptGuidanceModalProps) {
  const { t } = useTranslation();
  const [targetType, setTargetType] = useState<'session' | 'employee'>('session');
  const [sessionId, setSessionId] = useState('');
  const [employeeId, setEmployeeId] = useState('');
  const [content, setContent] = useState('');
  const [extraNote, setExtraNote] = useState('');
  const [error, setError] = useState<string | null>(null);

  const sortedSessions = useMemo(
    () => [...sessions].sort((a, b) => activityTs(b) - activityTs(a)).slice(0, 40),
    [sessions]
  );

  useEffect(() => {
    if (!draft) return;
    setContent(draft.initialText);
    setExtraNote('');
    setError(null);
    if (sortedSessions.length > 0) {
      setTargetType('session');
      setSessionId(sortedSessions[0].session_id);
    } else if (employees.length > 0) {
      setTargetType('employee');
    }
    if (employees.length > 0) {
      setEmployeeId(employees[0].member_post_id);
    }
  }, [draft, sortedSessions, employees]);

  useEffect(() => {
    if (!draft) return;
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape' && !submitting) onClose();
    };
    document.addEventListener('keydown', onKeyDown);
    return () => document.removeEventListener('keydown', onKeyDown);
  }, [draft, submitting, onClose]);

  if (!draft) return null;

  const canConfirm =
    !submitting &&
    content.trim().length > 0 &&
    (targetType === 'session' ? Boolean(sessionId) : Boolean(employeeId));

  const handleConfirm = async () => {
    if (!canConfirm) return;
    setError(null);
    const chosenSession = sortedSessions.find((s) => s.session_id === sessionId);
    const chosenEmployee = employees.find((e) => e.member_post_id === employeeId);
    const targetName =
      targetType === 'session'
        ? chosenSession?.title || sessionId
        : chosenEmployee?.title || employeeId;
    try {
      await onSubmit(
        draft.channelId,
        {
          text: content.trim(),
          target_type: targetType,
          session_id: targetType === 'session' ? sessionId : undefined,
          employee_id: targetType === 'employee' ? employeeId : undefined,
          note: extraNote.trim() || undefined,
          cwd: targetType === 'employee' ? chosenEmployee?.cwd || undefined : undefined,
        },
        targetName
      );
    } catch (err) {
      setError(resolveWhisperErrorText(err, t));
    }
  };

  return createPortal(
    <div
      className="wh-modal-mask"
      data-testid="fr-adopt-modal"
      onClick={(e) => {
        if (e.target === e.currentTarget && !submitting) onClose();
      }}
    >
      <div className="wh-modal" role="dialog" aria-modal="true" aria-labelledby="fr-adopt-title">
        <div className="wh-modal-hd">
          <h3 id="fr-adopt-title">
            <Bot size={15} strokeWidth={1.6} />
            {t('whisper.adopt.title')}
          </h3>
          <button
            type="button"
            className="wh-btn wh-btn--icon wh-btn--ghost"
            disabled={submitting}
            aria-label={t('whisper.common.close')}
            onClick={onClose}
          >
            <X size={14} strokeWidth={1.6} />
          </button>
        </div>

        <div className="wh-modal-bd">
          <div className="wh-banner is-ok">
            <Shield size={15} strokeWidth={1.6} className="wh-banner-ico" />
            <div className="wh-banner-body">{t('whisper.adopt.safeBanner')}</div>
          </div>

          <div className="wh-field">
            <label>
              <span>{t('whisper.adopt.step1Label')}</span>
            </label>
            <div className="fr-target-grid">
              <button
                type="button"
                className={`fr-target-opt ${targetType === 'session' ? 'on' : ''}`}
                data-testid="fr-adopt-mode-session"
                aria-pressed={targetType === 'session'}
                onClick={() => setTargetType('session')}
              >
                <b>{t('whisper.adopt.modeSessionTitle')}</b>
                <span>{t('whisper.adopt.modeSessionDesc')}</span>
              </button>
              <button
                type="button"
                className={`fr-target-opt ${targetType === 'employee' ? 'on' : ''}`}
                data-testid="fr-adopt-mode-employee"
                aria-pressed={targetType === 'employee'}
                onClick={() => setTargetType('employee')}
              >
                <b>{t('whisper.adopt.modeEmployeeTitle')}</b>
                <span>{t('whisper.adopt.modeEmployeeDesc')}</span>
              </button>
            </div>

            {targetType === 'session' ? (
              sortedSessions.length > 0 ? (
                <select
                  className="wh-select"
                  data-testid="fr-adopt-session-select"
                  style={{ marginTop: 4 }}
                  value={sessionId}
                  onChange={(e) => setSessionId(e.target.value)}
                >
                  {sortedSessions.map((s) => (
                    <option key={s.session_id} value={s.session_id}>
                      {s.title || s.session_id}
                      {s.employee_title ? ` · ${s.employee_title}` : ''}
                    </option>
                  ))}
                </select>
              ) : (
                <div className="wh-inline-hint" style={{ marginTop: 4 }}>
                  {t('whisper.adopt.noSessions')}
                </div>
              )
            ) : employees.length > 0 ? (
              <div className="fr-emp-pick-list" data-testid="fr-adopt-employee-list" style={{ marginTop: 4 }}>
                {employees.slice(0, 12).map((emp) => (
                  <button
                    key={emp.member_post_id}
                    type="button"
                    className={`fr-emp-pick ${employeeId === emp.member_post_id ? 'on' : ''}`}
                    data-testid={`fr-adopt-emp-${emp.member_post_id}`}
                    onClick={() => setEmployeeId(emp.member_post_id)}
                  >
                    <b>{emp.title}</b>
                    <span className="wh-trunc">{emp.description || emp.member_post_id}</span>
                  </button>
                ))}
              </div>
            ) : (
              <div className="wh-inline-hint" style={{ marginTop: 4 }}>
                {t('whisper.adopt.noEmployees')}
              </div>
            )}
          </div>

          <div className="wh-field">
            <label htmlFor="fr-adopt-content">
              <span>{t('whisper.adopt.step2Label', { from: draft.fromName })}</span>
            </label>
            <textarea
              id="fr-adopt-content"
              data-testid="fr-adopt-content"
              className="wh-textarea"
              rows={4}
              value={content}
              onChange={(e) => setContent(e.target.value)}
            />
          </div>

          <div className="wh-field">
            <label htmlFor="fr-adopt-note">
              <span>{t('whisper.adopt.step3Label')}</span>
            </label>
            <input
              id="fr-adopt-note"
              data-testid="fr-adopt-note"
              className="wh-input"
              type="text"
              placeholder={t('whisper.adopt.notePlaceholder')}
              value={extraNote}
              onChange={(e) => setExtraNote(e.target.value)}
            />
          </div>

          {error ? (
            <div className="wh-inline-err" data-testid="fr-adopt-error">
              <AlertTriangle size={14} strokeWidth={1.6} style={{ flexShrink: 0, marginTop: 2 }} />
              <span>{error}</span>
            </div>
          ) : null}
        </div>

        <div className="wh-modal-ft">
          <button
            type="button"
            className="wh-btn wh-btn--lg"
            disabled={submitting}
            onClick={onClose}
          >
            {t('whisper.common.cancel')}
          </button>
          <button
            type="button"
            className="wh-btn wh-btn--primary wh-btn--lg"
            data-testid="fr-adopt-confirm-btn"
            disabled={!canConfirm}
            onClick={() => void handleConfirm()}
          >
            {submitting ? (
              <Loader2 size={14} strokeWidth={1.6} className="cs-spin" />
            ) : (
              <Send size={13} strokeWidth={1.6} />
            )}
            {submitting ? t('whisper.adopt.sendingBtn') : t('whisper.adopt.confirmBtn')}
          </button>
        </div>
      </div>
    </div>,
    document.body
  );
}
