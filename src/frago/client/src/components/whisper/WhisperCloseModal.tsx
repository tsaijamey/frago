import { useEffect } from 'react';
import { createPortal } from 'react-dom';
import { useTranslation } from 'react-i18next';
import { AlertTriangle, Loader2, Trash2, X } from 'lucide-react';

export interface WhisperCloseModalProps {
  open: boolean;
  peerLabel: string;
  closing: boolean;
  onCancel: () => void;
  onConfirm: () => void;
}

export default function WhisperCloseModal({
  open,
  peerLabel,
  closing,
  onCancel,
  onConfirm,
}: WhisperCloseModalProps) {
  const { t } = useTranslation();

  useEffect(() => {
    if (!open) return;
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape' && !closing) onCancel();
    };
    document.addEventListener('keydown', onKeyDown);
    return () => document.removeEventListener('keydown', onKeyDown);
  }, [open, closing, onCancel]);

  if (!open) return null;

  return createPortal(
    <div
      className="wh-modal-mask"
      data-testid="wh-close-modal"
      onClick={(e) => {
        if (e.target === e.currentTarget && !closing) onCancel();
      }}
    >
      <div
        className="wh-modal"
        role="dialog"
        aria-modal="true"
        aria-labelledby="wh-close-modal-title"
      >
        <div className="wh-modal-hd">
          <h3 id="wh-close-modal-title">
            <AlertTriangle size={15} strokeWidth={1.7} style={{ color: 'var(--accent-error)' }} />
            {t('whisper.closeModal.title', { peer: peerLabel })}
          </h3>
          <button
            type="button"
            className="wh-btn wh-btn--icon wh-btn--ghost"
            disabled={closing}
            aria-label={t('whisper.common.close')}
            onClick={onCancel}
          >
            <X size={14} strokeWidth={1.6} />
          </button>
        </div>

        <div className="wh-modal-bd">
          <div>{t('whisper.closeModal.intro')}</div>
          <ul className="wh-conseq-list">
            <li>
              <span className="wh-step-no">1</span>
              <span>
                {t('whisper.closeModal.item1Prefix')}
                <b>{t('whisper.closeModal.item1Bold')}</b>
                {t('whisper.closeModal.item1Suffix')}
              </span>
            </li>
            <li>
              <span className="wh-step-no">2</span>
              <span>
                {t('whisper.closeModal.item2Prefix')}
                <b>{t('whisper.closeModal.item2Bold')}</b>
                {t('whisper.closeModal.item2Suffix')}
              </span>
            </li>
            <li>
              <span className="wh-step-no">3</span>
              <span>
                {t('whisper.closeModal.item3Prefix')}
                <b>{t('whisper.closeModal.item3Bold')}</b>
                {t('whisper.closeModal.item3Suffix')}
              </span>
            </li>
          </ul>
        </div>

        <div className="wh-modal-ft">
          <button
            type="button"
            className="wh-btn wh-btn--lg"
            data-testid="wh-close-cancel-btn"
            disabled={closing}
            onClick={onCancel}
          >
            {t('whisper.common.cancel')}
          </button>
          <button
            type="button"
            className="wh-btn wh-btn--lg wh-btn--danger-solid"
            data-testid="wh-close-confirm-btn"
            disabled={closing}
            onClick={onConfirm}
          >
            {closing ? (
              <Loader2 size={14} strokeWidth={1.6} className="cs-spin" />
            ) : (
              <Trash2 size={14} strokeWidth={1.6} />
            )}
            {closing ? t('whisper.closeModal.closingBtn') : t('whisper.closeModal.confirmBtn')}
          </button>
        </div>
      </div>
    </div>,
    document.body
  );
}
