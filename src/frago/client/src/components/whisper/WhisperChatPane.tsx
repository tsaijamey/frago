import { useEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import {
  AlertTriangle,
  Bot,
  Check,
  Clock,
  Copy,
  IdCard,
  Loader2,
  Lock,
  MessageSquare,
  Pencil,
  Quote,
  RefreshCw,
  Send,
  Shield,
  Sparkles,
  Trash2,
  X,
} from 'lucide-react';
import type { WorkbenchSession } from '@/hooks/useWorkbenchSessions';
import {
  isWhisperTerminalState,
  WHISPER_GUIDANCE_TOPICS,
  type WhisperChannelProjection,
  type WhisperGuidanceTopic,
  type WhisperMessageProjection,
  type WhisperPolicyProjection,
  type WhisperPolicyRead,
  type WhisperUiPolicyChange,
} from '@/ontology/readonlyProjection';
import WhisperPolicyBar from './WhisperPolicyBar';
import type { AttachedSessionQuote } from './QuoteSnippetModal';
import {
  copyTextWithFallback,
  formatSasCode,
  formatWhisperClockTime,
  getFriendDisplayName,
  getFriendSpecialties,
  parseProfileCardBody,
} from './whisperUtils';

export interface AdoptedReceiptInfo {
  targetName: string;
  sessionId: string | null;
}

export interface WhisperChatPaneProps {
  channel: WhisperChannelProjection;
  messages: WhisperMessageProjection[];
  messagesLoading: boolean;
  policy: WhisperPolicyProjection;
  sessions: WorkbenchSession[];
  boundSessionTitle: string | null;
  draft: string;
  composeMode: 'chat' | 'agent_guidance';
  guidanceTopic: WhisperGuidanceTopic;
  attachedQuote: AttachedSessionQuote | null;
  adoptedReceipts: Record<string, AdoptedReceiptInfo>;
  sending: boolean;
  sendingProfile: boolean;
  checking: boolean;
  savingPolicy: boolean;
  savingSession: boolean;
  readOnlyMode?: boolean;
  gapDismissed: boolean;
  onChangeDraft: (value: string) => void;
  onChangeComposeMode: (mode: 'chat' | 'agent_guidance') => void;
  onChangeGuidanceTopic: (topic: WhisperGuidanceTopic) => void;
  onOpenQuoteModal: () => void;
  onClearAttachedQuote: () => void;
  onSend: () => void;
  onSendProfileCard: () => void;
  onCheckNew: () => void;
  onEditFriend: () => void;
  onAdoptMessage: (msg: WhisperMessageProjection) => void;
  onCopiedText: () => void;
  onRequestCloseModal: () => void;
  onDismissGap: () => void;
  onOpenBoundSession: (sessionId: string) => void;
  onChangePolicy: (patch: { read?: WhisperPolicyRead; change?: WhisperUiPolicyChange }) => void;
  onChangeBoundSession: (sessionId: string) => void;
  onGoToAssist: () => void;
}

export default function WhisperChatPane({
  channel,
  messages,
  messagesLoading,
  policy,
  sessions,
  boundSessionTitle,
  draft,
  composeMode,
  guidanceTopic,
  attachedQuote,
  adoptedReceipts,
  sending,
  sendingProfile,
  checking,
  savingPolicy,
  savingSession,
  readOnlyMode = false,
  gapDismissed,
  onChangeDraft,
  onChangeComposeMode,
  onChangeGuidanceTopic,
  onOpenQuoteModal,
  onClearAttachedQuote,
  onSend,
  onSendProfileCard,
  onCheckNew,
  onEditFriend,
  onAdoptMessage,
  onCopiedText,
  onRequestCloseModal,
  onDismissGap,
  onOpenBoundSession,
  onChangePolicy,
  onChangeBoundSession,
  onGoToAssist,
}: WhisperChatPaneProps) {
  const { t } = useTranslation();
  const [sasPopOpen, setSasPopOpen] = useState(false);
  const sasWrapRef = useRef<HTMLDivElement | null>(null);
  const streamRef = useRef<HTMLDivElement | null>(null);

  const terminal = isWhisperTerminalState(channel.local_state);
  const effectiveReadOnly = terminal || readOnlyMode;
  const cloudCleared = channel.unacked_cloud_frames === 0;
  const displayName = getFriendDisplayName(channel, t);
  const specialties = getFriendSpecialties(channel);
  const showHandle = Boolean(channel.peer_login && displayName !== `@${channel.peer_login}`);

  useEffect(() => {
    setSasPopOpen(false);
  }, [channel.channel_id]);

  useEffect(() => {
    if (!sasPopOpen) return;
    const onMouseDown = (e: MouseEvent) => {
      if (sasWrapRef.current && !sasWrapRef.current.contains(e.target as Node)) {
        setSasPopOpen(false);
      }
    };
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape') setSasPopOpen(false);
    };
    document.addEventListener('mousedown', onMouseDown);
    document.addEventListener('keydown', onKeyDown);
    return () => {
      document.removeEventListener('mousedown', onMouseDown);
      document.removeEventListener('keydown', onKeyDown);
    };
  }, [sasPopOpen]);

  useEffect(() => {
    if (streamRef.current) {
      streamRef.current.scrollTop = streamRef.current.scrollHeight;
    }
  }, [channel.channel_id, messages.length]);

  const handleCopyMessage = async (text: string) => {
    const ok = await copyTextWithFallback(text);
    if (ok) onCopiedText();
  };

  const canSend = (draft.trim().length > 0 || Boolean(attachedQuote)) && !sending;

  const handleKeyDown = (e: React.KeyboardEvent<HTMLTextAreaElement>) => {
    if (e.key === 'Enter' && !e.shiftKey && !e.nativeEvent.isComposing) {
      e.preventDefault();
      if (canSend) {
        onSend();
      }
    }
  };

  const resolveTopicLabel = (topic: string): string => {
    if (
      topic === 'prompt' ||
      topic === 'employee' ||
      topic === 'debug' ||
      topic === 'general'
    ) {
      return t(`whisper.guidance.topics.${topic}`);
    }
    return t('whisper.guidance.topics.general');
  };

  const renderMessageContent = (m: WhisperMessageProjection) => {
    const isMine = m.direction === 'outbound';
    const receiptKey = `${channel.channel_id}:${m.direction}:${m.seq}`;
    const adopted = adoptedReceipts[receiptKey];

    if (m.message_kind === 'profile_card') {
      const parsed = parseProfileCardBody(
        m.text,
        isMine ? t('whisper.chat.senderSelf') : displayName
      );
      const cardAv = (parsed.displayName || m.sender_login || '?').slice(0, 1).toUpperCase();
      return (
        <div className="fr-card-msg" data-testid={`fr-profile-card-${m.direction}-${m.seq}`}>
          <div className="fr-card-msg-top">
            <span className="wh-ch-av">{cardAv}</span>
            <div style={{ flex: 1, minWidth: 0 }}>
              <div style={{ fontSize: 13.5, fontWeight: 600, color: 'var(--text-primary)' }}>
                {parsed.displayName || displayName}
              </div>
              {m.sender_login ? (
                <div className="wh-chat-handle">@{m.sender_login}</div>
              ) : null}
            </div>
            <span className="wh-tag">
              {isMine ? t('whisper.chat.sharedProfileCard') : t('whisper.chat.peerProfileTag')}
            </span>
          </div>
          {parsed.specialties.length > 0 ? (
            <div style={{ display: 'flex', gap: 5, flexWrap: 'wrap' }}>
              {parsed.specialties.map((sp) => (
                <span key={sp} className="fr-spec-chip">
                  {sp}
                </span>
              ))}
            </div>
          ) : null}
          {parsed.bio ? <div className="fr-card-msg-bio">{parsed.bio}</div> : null}
        </div>
      );
    }

    if (m.message_kind === 'agent_guidance') {
      return (
        <div className="fr-guide-card" data-testid={`fr-guide-card-${m.direction}-${m.seq}`}>
          <div className="fr-guide-hd">
            <span className="fr-guide-hd-l">
              <Sparkles size={14} strokeWidth={1.6} />
              {t('whisper.guidance.cardTitle')}
            </span>
            <span className="fr-guide-purpose">{resolveTopicLabel(m.guidance_topic)}</span>
          </div>
          <div className="fr-guide-bd">
            <div className="wh-msg-txt">{m.text}</div>
          </div>
          <div className="fr-guide-ft">
            <div className="fr-guide-ft-acts">
              {!readOnlyMode ? (
                <button
                  type="button"
                  className="fr-msg-act-link is-adopt"
                  data-testid={`fr-adopt-btn-${m.seq}`}
                  onClick={() => onAdoptMessage(m)}
                >
                  <Bot size={12} strokeWidth={1.6} />
                  {t('whisper.guidance.adoptBtn')}
                </button>
              ) : null}
              <button
                type="button"
                className="fr-msg-act-link"
                data-testid={`fr-copy-btn-${m.seq}`}
                onClick={() => void handleCopyMessage(m.text)}
              >
                <Copy size={12} strokeWidth={1.6} />
                {t('whisper.guidance.copyGuidanceBtn')}
              </button>
            </div>
            {adopted ? (
              <button
                type="button"
                className="fr-adopted-receipt"
                data-testid={`fr-adopted-receipt-${m.seq}`}
                onClick={() => {
                  if (adopted.sessionId) onOpenBoundSession(adopted.sessionId);
                }}
              >
                <Check size={12} strokeWidth={1.8} />
                {t('whisper.adopt.adoptedToast', { target: adopted.targetName })}
                {adopted.sessionId ? ` · ${t('whisper.adopt.goToSessionBtn')} ›` : ''}
              </button>
            ) : null}
          </div>
        </div>
      );
    }

    return <div className="wh-msg-bubble wh-msg-txt">{m.text}</div>;
  };

  return (
    <>
      <div className="wh-chat-hd" data-testid="wh-chat-header">
        <div className="wh-chat-hd-l">
          <div className="wh-chat-peer-row">
            <span className="wh-chat-peer-name" data-testid="fr-chat-peer-name">
              {displayName}
            </span>
            {showHandle ? <span className="wh-chat-handle">@{channel.peer_login}</span> : null}

            {!readOnlyMode ? (
              <button
                type="button"
                className="wh-btn wh-btn--icon wh-btn--ghost"
                style={{ width: 24, height: 24 }}
                data-testid="fr-edit-friend-btn"
                title={t('whisper.chat.editFriendAria')}
                aria-label={t('whisper.chat.editFriendAria')}
                onClick={onEditFriend}
              >
                <Pencil size={12} strokeWidth={1.6} />
              </button>
            ) : null}

            {specialties.map((tag) => (
              <span key={tag} className="fr-spec-chip">
                {tag}
              </span>
            ))}
          </div>

          <div className="wh-chat-sub">
            <div className="wh-sas-pop-wrap" ref={sasWrapRef}>
              <button
                type="button"
                className={`wh-meta-pill is-btn ${!terminal && cloudCleared ? 'is-cloud-clear' : ''}`}
                data-testid="wh-chat-sas-chip"
                aria-expanded={sasPopOpen}
                onClick={() => setSasPopOpen((v) => !v)}
              >
                <Shield size={11} strokeWidth={1.6} />
                {terminal
                  ? t('whisper.chat.privacyArchived')
                  : cloudCleared
                    ? t('whisper.chat.privacyCleared')
                    : t('whisper.chat.privacyPending', { n: channel.unacked_cloud_frames })}
              </button>
              {sasPopOpen ? (
                <div className="wh-sas-pop" data-testid="wh-sas-popover" role="dialog">
                  <div className="wh-sas-pop-title">{t('whisper.chat.sasPopoverTitle')}</div>
                  <div className="wh-sas-pop-note">{t('whisper.chat.sasPopoverNote')}</div>
                  {channel.sas_code ? (
                    <div className="wh-sas-pop-code" style={{ marginTop: 6 }}>
                      {formatSasCode(channel.sas_code)}
                    </div>
                  ) : null}
                </div>
              ) : null}
            </div>

            {channel.friend_note ? (
              <span className="wh-trunc" style={{ maxWidth: 360 }}>
                {channel.friend_note}
              </span>
            ) : null}
          </div>
        </div>

        {!effectiveReadOnly ? (
          <div className="wh-chat-hd-r">
            <button
              type="button"
              className="wh-btn"
              data-testid="wh-check-new-btn"
              disabled={checking}
              onClick={onCheckNew}
            >
              {checking ? (
                <Loader2 size={13} strokeWidth={1.6} className="cs-spin" />
              ) : (
                <RefreshCw size={13} strokeWidth={1.6} />
              )}
              {t('whisper.chat.checkNowBtn')}
            </button>
            <button
              type="button"
              className="wh-btn"
              data-testid="fr-send-card-btn"
              disabled={sendingProfile}
              onClick={onSendProfileCard}
            >
              {sendingProfile ? (
                <Loader2 size={13} strokeWidth={1.6} className="cs-spin" />
              ) : (
                <IdCard size={13} strokeWidth={1.6} />
              )}
              {t('whisper.chat.sendCardBtn')}
            </button>
            <button
              type="button"
              className="wh-btn wh-btn--danger"
              data-testid="wh-close-channel-btn"
              onClick={onRequestCloseModal}
            >
              <Trash2 size={13} strokeWidth={1.6} />
              {t('whisper.chat.removeFriendBtn')}
            </button>
          </div>
        ) : null}
      </div>

      {channel.has_gap_warning && !gapDismissed && !terminal ? (
        <div className="wh-gap-banner" data-testid="wh-gap-warning-banner">
          <div className="wh-gap-banner-l">
            <AlertTriangle size={14} strokeWidth={1.6} style={{ flexShrink: 0 }} />
            <span>{t('whisper.chat.gapWarning')}</span>
          </div>
          <button
            type="button"
            className="wh-btn wh-btn--icon wh-btn--ghost"
            style={{ width: 22, height: 22 }}
            title={t('whisper.chat.dismissGap')}
            aria-label={t('whisper.chat.dismissGap')}
            onClick={onDismissGap}
          >
            <X size={13} strokeWidth={1.6} />
          </button>
        </div>
      ) : null}

      <div className="wh-msg-stream" ref={streamRef} data-testid="wh-msg-stream">
        {messagesLoading && messages.length === 0 ? (
          <div className="wh-empty-msg">{t('whisper.common.loading')}</div>
        ) : messages.length === 0 ? (
          <div className="wh-empty-msg">
            {terminal ? t('whisper.chat.noHistoryMessages') : t('whisper.chat.emptyActiveHint')}
          </div>
        ) : (
          messages.map((m) => {
            const isMine = m.direction === 'outbound';
            const isAgent = m.sender_role === 'agent';
            const isSwept = isMine && m.seq <= channel.peer_acked_own_seq;
            const timeStr = formatWhisperClockTime(m.sent_at || m.recorded_at);
            const receiptKey = `${channel.channel_id}:${m.direction}:${m.seq}`;
            const adopted = adoptedReceipts[receiptKey];

            return (
              <div
                key={`${m.direction}-${m.seq}-${m.recorded_at}`}
                className={`wh-msg-row ${isMine ? 'is-mine' : 'is-peer'}`}
                data-testid={`wh-msg-${m.direction}-${m.seq}`}
              >
                <div className="wh-msg-meta">
                  <span>{isMine ? t('whisper.chat.senderSelf') : displayName}</span>
                  {isAgent ? (
                    <span className="wh-role-chip is-agent">{t('whisper.chat.roleAgent')}</span>
                  ) : null}
                  {timeStr ? <span className="wh-mono">{timeStr}</span> : null}
                </div>

                {renderMessageContent(m)}

                {isMine ? (
                  <div
                    className={`wh-msg-foot ${isSwept ? 'is-swept' : ''}`}
                    data-testid={`wh-receipt-${m.seq}`}
                  >
                    {isSwept ? (
                      <Check size={12} strokeWidth={1.8} />
                    ) : (
                      <Clock size={12} strokeWidth={1.6} />
                    )}
                    <span>
                      {isSwept
                        ? t('whisper.chat.receiptCleared')
                        : t('whisper.chat.receiptPending')}
                    </span>
                  </div>
                ) : m.message_kind === 'chat' ? (
                  <div className="wh-msg-foot">
                    {!readOnlyMode ? (
                      <button
                        type="button"
                        className="fr-msg-act-link is-adopt"
                        data-testid={`fr-adopt-btn-${m.seq}`}
                        onClick={() => onAdoptMessage(m)}
                      >
                        <Bot size={12} strokeWidth={1.6} />
                        {t('whisper.guidance.adoptBtn')}
                      </button>
                    ) : null}
                    <button
                      type="button"
                      className="fr-msg-act-link"
                      onClick={() => void handleCopyMessage(m.text)}
                    >
                      <Copy size={12} strokeWidth={1.6} />
                      {t('whisper.common.copy')}
                    </button>
                    {adopted ? (
                      <button
                        type="button"
                        className="fr-adopted-receipt"
                        onClick={() => {
                          if (adopted.sessionId) onOpenBoundSession(adopted.sessionId);
                        }}
                      >
                        <Check size={12} strokeWidth={1.8} />
                        {t('whisper.adopt.adoptedToast', { target: adopted.targetName })}
                      </button>
                    ) : null}
                  </div>
                ) : null}
              </div>
            );
          })
        )}
      </div>

      {effectiveReadOnly ? (
        <div className="wh-ro-footer" data-testid="wh-terminal-readonly-bar">
          <Lock size={15} strokeWidth={1.6} style={{ flexShrink: 0, color: 'var(--text-muted)' }} />
          <span>
            {terminal ? t('whisper.chat.terminalReadonlyBar') : t('whisper.chat.offlineReadonlyBar')}
          </span>
        </div>
      ) : (
        <>
          <div className="wh-composer" data-testid="wh-composer">
            <div className="fr-comp-bar">
              <div className="fr-comp-bar-l">
                <div className="fr-intent-seg" role="group">
                  <button
                    type="button"
                    className={composeMode === 'chat' ? 'on' : ''}
                    data-testid="fr-mode-chat"
                    aria-pressed={composeMode === 'chat'}
                    onClick={() => onChangeComposeMode('chat')}
                  >
                    <MessageSquare size={12} strokeWidth={1.6} />
                    {t('whisper.guidance.modeChat')}
                  </button>
                  <button
                    type="button"
                    className={composeMode === 'agent_guidance' ? 'on is-guide' : ''}
                    data-testid="fr-mode-guidance"
                    aria-pressed={composeMode === 'agent_guidance'}
                    onClick={() => onChangeComposeMode('agent_guidance')}
                  >
                    <Sparkles size={12} strokeWidth={1.6} />
                    {t('whisper.guidance.modeGuidance')}
                  </button>
                </div>

                {composeMode === 'agent_guidance' ? (
                  <div className="fr-purpose-row" data-testid="fr-guidance-topics">
                    {WHISPER_GUIDANCE_TOPICS.map((topic) => (
                      <button
                        key={topic}
                        type="button"
                        className={`fr-purpose-pill ${guidanceTopic === topic ? 'on' : ''}`}
                        data-testid={`fr-topic-${topic}`}
                        aria-pressed={guidanceTopic === topic}
                        onClick={() => onChangeGuidanceTopic(topic)}
                      >
                        {resolveTopicLabel(topic)}
                      </button>
                    ))}
                  </div>
                ) : null}
              </div>

              <div className="fr-comp-bar-r">
                <button
                  type="button"
                  className="wh-btn"
                  style={{ height: 26, fontSize: 11.5 }}
                  data-testid="fr-open-quote-btn"
                  onClick={onOpenQuoteModal}
                >
                  <Quote size={12} strokeWidth={1.6} />
                  {t('whisper.guidance.quoteBtn')}
                </button>
              </div>
            </div>

            {attachedQuote ? (
              <div className="fr-quote-slot" data-testid="fr-attached-quote-slot">
                <div className="fr-quote-slot-body">
                  <div className="fr-quote-slot-hd">
                    <Quote size={12} strokeWidth={1.6} />
                    <span>
                      {t('whisper.quote.slotHeader')} · {attachedQuote.session_title}
                    </span>
                  </div>
                  <div className="wh-trunc" style={{ fontSize: 11.5, color: 'var(--text-secondary)' }}>
                    {attachedQuote.text}
                  </div>
                </div>
                <button
                  type="button"
                  className="wh-btn wh-btn--icon wh-btn--ghost"
                  style={{ width: 22, height: 22 }}
                  data-testid="fr-remove-quote-btn"
                  aria-label={t('whisper.quote.removeAria')}
                  onClick={onClearAttachedQuote}
                >
                  <X size={13} strokeWidth={1.6} />
                </button>
              </div>
            ) : null}

            <div className="wh-composer-box">
              <textarea
                data-testid="wh-composer-input"
                className="wh-composer-ta"
                rows={composeMode === 'agent_guidance' ? 2 : 1}
                placeholder={
                  composeMode === 'agent_guidance'
                    ? t('whisper.chat.composerGuidancePlaceholder')
                    : t('whisper.chat.composerPlaceholder')
                }
                value={draft}
                disabled={sending}
                onChange={(e) => onChangeDraft(e.target.value)}
                onKeyDown={handleKeyDown}
              />
              <button
                type="button"
                className="wh-btn wh-btn--primary"
                data-testid="wh-send-btn"
                disabled={!canSend}
                onClick={onSend}
              >
                {sending ? (
                  <Loader2 size={13} strokeWidth={1.6} className="cs-spin" />
                ) : (
                  <Send size={13} strokeWidth={1.6} />
                )}
                {composeMode === 'agent_guidance'
                  ? t('whisper.guidance.sendGuidanceBtn')
                  : t('whisper.chat.sendBtn')}
              </button>
            </div>
          </div>

          <WhisperPolicyBar
            channel={channel}
            policy={policy}
            sessions={sessions}
            boundSessionTitle={boundSessionTitle}
            savingPolicy={savingPolicy}
            savingSession={savingSession}
            onChangePolicy={onChangePolicy}
            onChangeBoundSession={onChangeBoundSession}
            onGoToAssist={onGoToAssist}
          />
        </>
      )}
    </>
  );
}
