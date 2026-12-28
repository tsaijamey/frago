import { useEffect, useState } from 'react';
import { createPortal } from 'react-dom';
import { useTranslation } from 'react-i18next';
import { Check, Loader2, Pencil, X } from 'lucide-react';
import type { WhisperChannelProjection } from '@/ontology/readonlyProjection';

export interface FriendMetaModalProps {
  channel: WhisperChannelProjection | null;
  saving: boolean;
  onClose: () => void;
  onSave: (
    channelId: string,
    payload: { friend_alias: string; friend_tags: string[]; friend_note: string }
  ) => Promise<void>;
}

export default function FriendMetaModal({
  channel,
  saving,
  onClose,
  onSave,
}: FriendMetaModalProps) {
  const { t } = useTranslation();
  const [alias, setAlias] = useState('');
  const [tagsText, setTagsText] = useState('');
  const [note, setNote] = useState('');

  useEffect(() => {
    if (!channel) return;
    setAlias(channel.friend_alias ?? '');
    setTagsText((channel.friend_tags ?? []).join(', '));
    setNote(channel.friend_note ?? '');
  }, [channel]);

  useEffect(() => {
    if (!channel) return;
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape' && !saving) onClose();
    };
    document.addEventListener('keydown', onKeyDown);
    return () => document.removeEventListener('keydown', onKeyDown);
  }, [channel, saving, onClose]);

  if (!channel) return null;

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (saving) return;
    const parsedTags = tagsText
      .split(/[,，、/]+/)
      .map((s) => s.trim().slice(0, 32))
      .filter(Boolean)
      .filter((s, idx, arr) => arr.indexOf(s) === idx)
      .slice(0, 6);
    await onSave(channel.channel_id, {
      friend_alias: alias.trim(),
      friend_tags: parsedTags,
      friend_note: note.trim(),
    });
  };

  return createPortal(
    <div
      className="wh-modal-mask"
      data-testid="fr-edit-friend-modal"
      onClick={(e) => {
        if (e.target === e.currentTarget && !saving) onClose();
      }}
    >
      <form
        className="wh-modal"
        style={{ width: 'min(460px, 94vw)' }}
        role="dialog"
        aria-modal="true"
        aria-labelledby="fr-edit-friend-title"
        onSubmit={(e) => void handleSubmit(e)}
      >
        <div className="wh-modal-hd">
          <h3 id="fr-edit-friend-title">
            <Pencil size={14} strokeWidth={1.6} />
            {t('whisper.editFriend.title')}
          </h3>
          <button
            type="button"
            className="wh-btn wh-btn--icon wh-btn--ghost"
            disabled={saving}
            aria-label={t('whisper.common.close')}
            onClick={onClose}
          >
            <X size={14} strokeWidth={1.6} />
          </button>
        </div>

        <div className="wh-modal-bd">
          <div className="wh-field">
            <label htmlFor="fr-edit-alias">
              <span>{t('whisper.editFriend.aliasLabel')}</span>
              {channel.peer_login ? (
                <span className="wh-mono" style={{ fontSize: 11, color: 'var(--text-muted)' }}>
                  @{channel.peer_login}
                </span>
              ) : null}
            </label>
            <input
              id="fr-edit-alias"
              data-testid="fr-edit-alias-input"
              className="wh-input"
              type="text"
              maxLength={64}
              placeholder={t('whisper.editFriend.aliasPlaceholder')}
              value={alias}
              onChange={(e) => setAlias(e.target.value)}
            />
          </div>

          <div className="wh-field">
            <label htmlFor="fr-edit-tags">
              <span>{t('whisper.editFriend.tagsLabel')}</span>
            </label>
            <input
              id="fr-edit-tags"
              data-testid="fr-edit-tags-input"
              className="wh-input"
              type="text"
              placeholder={t('whisper.editFriend.tagsPlaceholder')}
              value={tagsText}
              onChange={(e) => setTagsText(e.target.value)}
            />
          </div>

          <div className="wh-field">
            <label htmlFor="fr-edit-note">
              <span>{t('whisper.editFriend.noteLabel')}</span>
            </label>
            <textarea
              id="fr-edit-note"
              data-testid="fr-edit-note-input"
              className="wh-textarea"
              rows={2}
              maxLength={280}
              placeholder={t('whisper.editFriend.notePlaceholder')}
              value={note}
              onChange={(e) => setNote(e.target.value)}
            />
          </div>
        </div>

        <div className="wh-modal-ft">
          <button type="button" className="wh-btn wh-btn--lg" disabled={saving} onClick={onClose}>
            {t('whisper.common.cancel')}
          </button>
          <button
            type="submit"
            className="wh-btn wh-btn--primary wh-btn--lg"
            data-testid="fr-edit-friend-save"
            disabled={saving}
          >
            {saving ? (
              <Loader2 size={14} strokeWidth={1.6} className="cs-spin" />
            ) : (
              <Check size={14} strokeWidth={1.7} />
            )}
            {t('whisper.editFriend.saveBtn')}
          </button>
        </div>
      </form>
    </div>,
    document.body
  );
}
