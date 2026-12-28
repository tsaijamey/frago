import { useEffect, useState } from 'react';
import { createPortal } from 'react-dom';
import { useTranslation } from 'react-i18next';
import { Check, IdCard, Loader2, Send, X } from 'lucide-react';
import type { FriendProfileProjection } from '@/ontology/readonlyProjection';

export interface FriendProfileModalProps {
  open: boolean;
  login: string;
  profile: FriendProfileProjection;
  saving: boolean;
  canSendToCurrentFriend: boolean;
  onClose: () => void;
  onSave: (payload: { display_name: string; specialties: string[]; bio: string }) => Promise<void>;
  onSaveAndSend?: (payload: {
    display_name: string;
    specialties: string[];
    bio: string;
  }) => Promise<void>;
}

export default function FriendProfileModal({
  open,
  login,
  profile,
  saving,
  canSendToCurrentFriend,
  onClose,
  onSave,
  onSaveAndSend,
}: FriendProfileModalProps) {
  const { t } = useTranslation();
  const [displayName, setDisplayName] = useState(profile.display_name);
  const [specialties, setSpecialties] = useState<string[]>(profile.specialties);
  const [tagDraft, setTagDraft] = useState('');
  const [bio, setBio] = useState(profile.bio);

  useEffect(() => {
    if (!open) return;
    setDisplayName(profile.display_name);
    setSpecialties(profile.specialties);
    setBio(profile.bio);
    setTagDraft('');
  }, [open, profile]);

  useEffect(() => {
    if (!open) return;
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape' && !saving) onClose();
    };
    document.addEventListener('keydown', onKeyDown);
    return () => document.removeEventListener('keydown', onKeyDown);
  }, [open, saving, onClose]);

  if (!open) return null;

  const recommended = t('whisper.myCard.recommended', { returnObjects: true }) as string[];
  const recommendedList = Array.isArray(recommended) ? recommended : [];

  const addTag = (raw?: string) => {
    const cleaned = (raw ?? tagDraft).trim().slice(0, 32);
    if (!cleaned || specialties.length >= 6 || specialties.includes(cleaned)) return;
    setSpecialties((prev) => [...prev, cleaned]);
    if (raw === undefined) setTagDraft('');
  };

  const removeTag = (idx: number) => {
    setSpecialties((prev) => prev.filter((_, i) => i !== idx));
  };

  const buildPayload = () => ({
    display_name: displayName.trim(),
    specialties,
    bio: bio.trim(),
  });

  return createPortal(
    <div
      className="wh-modal-mask"
      data-testid="fr-mycard-modal"
      onClick={(e) => {
        if (e.target === e.currentTarget && !saving) onClose();
      }}
    >
      <div className="wh-modal" role="dialog" aria-modal="true" aria-labelledby="fr-mycard-title">
        <div className="wh-modal-hd">
          <h3 id="fr-mycard-title">
            <IdCard size={15} strokeWidth={1.6} />
            {t('whisper.myCard.title')}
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
            <label htmlFor="fr-mycard-name">
              <span>{t('whisper.myCard.displayNameLabel')}</span>
              {login ? (
                <span className="wh-mono" style={{ fontSize: 11, color: 'var(--text-muted)' }}>
                  @{login}
                </span>
              ) : null}
            </label>
            <input
              id="fr-mycard-name"
              data-testid="fr-mycard-name"
              className="wh-input"
              type="text"
              maxLength={64}
              placeholder={t('whisper.myCard.displayNamePlaceholder')}
              value={displayName}
              onChange={(e) => setDisplayName(e.target.value)}
            />
          </div>

          <div className="wh-field">
            <label htmlFor="fr-mycard-tag-input">
              <span>{t('whisper.myCard.specialtiesLabel', { count: specialties.length })}</span>
            </label>
            {specialties.length > 0 ? (
              <div className="fr-tag-editor" data-testid="fr-mycard-tags">
                {specialties.map((tag, idx) => (
                  <span key={tag} className="fr-tag-edit-pill">
                    <span>{tag}</span>
                    <button
                      type="button"
                      aria-label={`${t('whisper.common.close')} ${tag}`}
                      onClick={() => removeTag(idx)}
                    >
                      <X size={11} strokeWidth={1.8} />
                    </button>
                  </span>
                ))}
              </div>
            ) : null}
            <div style={{ display: 'flex', gap: 6, marginTop: 2 }}>
              <input
                id="fr-mycard-tag-input"
                data-testid="fr-mycard-tag-input"
                className="wh-input"
                style={{ height: 30, padding: '0 10px', fontSize: 12 }}
                type="text"
                maxLength={32}
                disabled={specialties.length >= 6}
                placeholder={t('whisper.myCard.specialtyPlaceholder')}
                value={tagDraft}
                onChange={(e) => setTagDraft(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === 'Enter') {
                    e.preventDefault();
                    addTag();
                  }
                }}
              />
              <button
                type="button"
                className="wh-btn"
                data-testid="fr-mycard-tag-add"
                disabled={!tagDraft.trim() || specialties.length >= 6}
                onClick={() => addTag()}
              >
                {t('whisper.myCard.addTagBtn')}
              </button>
            </div>
            <div style={{ display: 'flex', gap: 5, flexWrap: 'wrap', marginTop: 2 }}>
              {recommendedList
                .filter((s) => !specialties.includes(s))
                .slice(0, 4)
                .map((s) => (
                  <button
                    key={s}
                    type="button"
                    className="fr-purpose-pill"
                    disabled={specialties.length >= 6}
                    onClick={() => addTag(s)}
                  >
                    + {s}
                  </button>
                ))}
            </div>
          </div>

          <div className="wh-field">
            <label htmlFor="fr-mycard-bio">
              <span>{t('whisper.myCard.bioLabel')}</span>
            </label>
            <textarea
              id="fr-mycard-bio"
              data-testid="fr-mycard-bio"
              className="wh-textarea"
              rows={2}
              maxLength={280}
              placeholder={t('whisper.myCard.bioPlaceholder')}
              value={bio}
              onChange={(e) => setBio(e.target.value)}
            />
          </div>
        </div>

        <div className="wh-modal-ft">
          {canSendToCurrentFriend && onSaveAndSend ? (
            <button
              type="button"
              className="wh-btn wh-btn--lg"
              data-testid="fr-mycard-save-send"
              disabled={saving}
              onClick={() => void onSaveAndSend(buildPayload())}
            >
              <Send size={13} strokeWidth={1.6} />
              {t('whisper.myCard.saveAndSendBtn')}
            </button>
          ) : null}
          <button
            type="button"
            className="wh-btn wh-btn--primary wh-btn--lg"
            data-testid="fr-mycard-save"
            disabled={saving}
            onClick={() => void onSave(buildPayload())}
          >
            {saving ? (
              <Loader2 size={14} strokeWidth={1.6} className="cs-spin" />
            ) : (
              <Check size={14} strokeWidth={1.7} />
            )}
            {t('whisper.myCard.saveBtn')}
          </button>
        </div>
      </div>
    </div>,
    document.body
  );
}
