import { useMemo, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { ChevronDown, ChevronRight, UserPlus } from 'lucide-react';
import type { WhisperChannelProjection } from '@/ontology/readonlyProjection';
import {
  formatWhisperRelativeTime,
  getFriendDisplayName,
  getFriendSpecialties,
  sortActiveChannels,
  sortArchiveChannels,
} from './whisperUtils';

export interface WhisperChannelRailProps {
  channels: WhisperChannelProjection[];
  selectedChannelId: string | null;
  subView: 'detail' | 'add-friend';
  archiveOpen: boolean;
  readOnlyMode?: boolean;
  onToggleArchive: () => void;
  onSelectChannel: (channelId: string) => void;
  onOpenAddFriend: () => void;
}

export default function WhisperChannelRail({
  channels,
  selectedChannelId,
  subView,
  archiveOpen,
  readOnlyMode = false,
  onToggleArchive,
  onSelectChannel,
  onOpenAddFriend,
}: WhisperChannelRailProps) {
  const { t } = useTranslation();
  const [searchQuery, setSearchQuery] = useState('');

  const matchesSearch = (ch: WhisperChannelProjection, q: string): boolean => {
    if (!q) return true;
    const hay = [
      ch.friend_alias,
      ch.peer_login,
      ch.expected_peer,
      ch.friend_note,
      ch.peer_profile?.display_name,
      ...getFriendSpecialties(ch),
    ]
      .filter(Boolean)
      .join(' ')
      .toLowerCase();
    return hay.includes(q);
  };

  const trimmedQuery = searchQuery.trim().toLowerCase();

  const activeList = useMemo(
    () => sortActiveChannels(channels).filter((ch) => matchesSearch(ch, trimmedQuery)),
    [channels, trimmedQuery]
  );
  const archiveList = useMemo(
    () => sortArchiveChannels(channels).filter((ch) => matchesSearch(ch, trimmedQuery)),
    [channels, trimmedQuery]
  );

  const getStateDisplay = (ch: WhisperChannelProjection) => {
    const st = ch.local_state;
    if (st === 'awaiting_confirmation') {
      return {
        label: t('whisper.state.awaitingConfirmation'),
        cls: 'is-confirm',
        dotCls: 'wh-dot--warn',
      };
    }
    if (st === 'awaiting_handshake') {
      if (ch.rejected_unauthorized_count > 0) {
        return {
          label: t('whisper.state.waitingWithBlocked', { n: ch.rejected_unauthorized_count }),
          cls: 'is-alert',
          dotCls: 'wh-dot--error',
        };
      }
      return {
        label: t('whisper.state.awaitingHandshake'),
        cls: '',
        dotCls: '',
      };
    }
    if (st === 'pending_activation') {
      return {
        label: t('whisper.state.pendingActivation'),
        cls: 'is-confirm',
        dotCls: 'wh-dot--warn',
      };
    }
    if (st === 'active') {
      return {
        label: ch.last_message_preview || t('whisper.state.active'),
        cls: '',
        dotCls: 'wh-dot--active',
      };
    }
    if (st === 'closed') {
      return { label: t('whisper.state.closed'), cls: 'is-muted', dotCls: '' };
    }
    if (st === 'revoked') {
      return { label: t('whisper.state.revoked'), cls: 'is-muted', dotCls: 'wh-dot--error' };
    }
    return { label: t('whisper.state.expired'), cls: 'is-muted', dotCls: '' };
  };

  const renderItem = (ch: WhisperChannelProjection) => {
    const selected = subView === 'detail' && selectedChannelId === ch.channel_id;
    const st = getStateDisplay(ch);
    const displayName = getFriendDisplayName(ch, t);
    const showHandle = Boolean(ch.peer_login && displayName !== `@${ch.peer_login}`);
    const avSource = ch.friend_alias || ch.peer_profile?.display_name || ch.peer_login || ch.expected_peer || '?';
    const avChar = avSource.slice(0, 1).toUpperCase();
    const specialties = getFriendSpecialties(ch);
    const visibleTags = specialties.slice(0, 2);
    const extraTagCount = specialties.length - visibleTags.length;
    const timeLabel = formatWhisperRelativeTime(ch.last_message_at || ch.updated_at || ch.created_at, t);

    return (
      <button
        key={ch.channel_id}
        type="button"
        className={`wh-ch-item ${selected ? 'sel' : ''}`}
        data-testid={`wh-ch-item-${ch.channel_id}`}
        aria-current={selected ? 'true' : undefined}
        onClick={() => onSelectChannel(ch.channel_id)}
      >
        <div className="wh-ch-row1">
          <span className="wh-ch-av">{avChar}</span>
          <span className="wh-ch-name-wrap">
            <span className="wh-ch-name wh-trunc">{displayName}</span>
            {showHandle ? <span className="wh-ch-handle wh-trunc">@{ch.peer_login}</span> : null}
          </span>
          {ch.unread_inbound_count > 0 ? (
            <span className="wh-ch-unread" data-testid={`wh-unread-${ch.channel_id}`}>
              {ch.unread_inbound_count}
            </span>
          ) : null}
          {ch.local_state === 'awaiting_confirmation' ? (
            <span
              className="wh-ch-unread is-alert"
              title={t('whisper.state.awaitingConfirmation')}
            >
              !
            </span>
          ) : null}
          {ch.local_state === 'awaiting_handshake' && ch.rejected_unauthorized_count > 0 ? (
            <span
              className="wh-ch-unread is-err"
              title={t('whisper.state.waitingWithBlocked', { n: ch.rejected_unauthorized_count })}
            >
              !
            </span>
          ) : null}
        </div>

        {visibleTags.length > 0 ? (
          <div className="fr-spec-row">
            {visibleTags.map((tag) => (
              <span key={tag} className="fr-spec-chip">
                {tag}
              </span>
            ))}
            {extraTagCount > 0 ? <span className="fr-spec-chip">+{extraTagCount}</span> : null}
          </div>
        ) : null}

        <div className="wh-ch-row2">
          <span className={`wh-ch-st wh-trunc ${st.cls}`}>
            <span className={`wh-dot ${st.dotCls}`} />
            <span className="wh-trunc">{st.label}</span>
          </span>
          {timeLabel ? <span className="wh-ch-tm">{timeLabel}</span> : null}
        </div>
      </button>
    );
  };

  return (
    <aside className="wh-rail" data-testid="wh-channel-rail">
      <div className="wh-rail-top">
        <button
          type="button"
          className="wh-btn wh-btn--primary fr-add-cta"
          data-testid="fr-add-friend-btn"
          disabled={readOnlyMode}
          onClick={onOpenAddFriend}
        >
          <UserPlus size={14} strokeWidth={1.7} />
          {t('whisper.rail.addBtn')}
        </button>
        <input
          type="text"
          className="fr-search-inp"
          data-testid="fr-rail-search"
          placeholder={t('whisper.rail.searchPlaceholder')}
          value={searchQuery}
          onChange={(e) => setSearchQuery(e.target.value)}
        />
      </div>

      <div className="wh-rail-list">
        <div className="wh-rail-sec-lbl">
          <span>{t('whisper.rail.activeHeading')}</span>
          <span className="wh-mono">{activeList.length}</span>
        </div>

        {activeList.length === 0 ? (
          <div className="wh-inline-hint" style={{ padding: '6px 8px' }}>
            {t('whisper.rail.noActive')}
          </div>
        ) : (
          activeList.map(renderItem)
        )}

        {archiveList.length > 0 ? (
          <>
            <button
              type="button"
              className="wh-archive-toggle"
              data-testid="wh-archive-toggle"
              aria-expanded={archiveOpen}
              onClick={onToggleArchive}
            >
              <span>{t('whisper.rail.archiveToggle', { n: archiveList.length })}</span>
              {archiveOpen ? (
                <ChevronDown size={13} strokeWidth={1.6} />
              ) : (
                <ChevronRight size={13} strokeWidth={1.6} />
              )}
            </button>
            {archiveOpen ? (
              <div className="wh-archive-list" data-testid="wh-archive-list">
                {archiveList.map(renderItem)}
              </div>
            ) : null}
          </>
        ) : null}
      </div>
    </aside>
  );
}
