/**
 * SessionRecipeOverlay — 会话内留背影保活配方模态浮层（PM-RELEASE-20261217-SESSION-RECIPE-OVERLAY-1）。
 *
 * 严格遵循双层同构本体与 06b 返修铁律：
 * - 全部显隐、折叠与交互状态均归 L1 会话作用域瞬态，不膨胀前端本体；
 * - 尺寸约 90vw × 88vh，复用全站 `.ui-modal-backdrop` 与 `.ui-modal-frame` 双层微边令牌，
 *   保留原会话背影；点背影执行保活收起（不卸载 iframe），点关闭钮才真正卸载；
 * - 常态 100% 纯净、零固定输入框，发问与语音由阶段 3 / 阶段 4 按需瞬时唤起。
 */

import { useCallback, useEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import {
  Layers,
  MessageSquarePlus,
  Mic,
  Minimize2,
  Monitor,
  RotateCw,
  X,
} from 'lucide-react';
import { recipeAppUrl } from '@/api/client';

export interface SessionRecipeOverlayRecord {
  sessionId: string;
  recipeName: string;
  recipeTitle?: string | null;
  slot: string;
  resourceId?: string;
  minimized: boolean;
  openedAt: number;
}

export interface SessionRecipeOverlayProps {
  /** 不可变绑定归属会话 ID（所有操作死锁在该会话，绝不跨会话串台）。 */
  boundSessionId: string;
  record: SessionRecipeOverlayRecord;
  /** 仅当所在会话是当前激活会话且未保活收起时可见与响应快捷键。 */
  visible: boolean;
  sessionRunning: boolean;
  onMinimize: (sessionId: string) => void;
  onClose: (sessionId: string) => void;
  onUpgradeToDesktop?: (recipeName: string, slot: string) => void;
}

export default function SessionRecipeOverlay({
  boundSessionId,
  record,
  visible,
  sessionRunning,
  onMinimize,
  onClose,
  onUpgradeToDesktop,
}: SessionRecipeOverlayProps) {
  const { t } = useTranslation();
  const [reloadKey, setReloadKey] = useState(0);
  const iframeRef = useRef<HTMLIFrameElement>(null);

  const src = recipeAppUrl(record.recipeName, record.slot === 'default' ? null : record.slot);
  const displayName =
    record.recipeTitle && record.recipeTitle !== record.recipeName
      ? record.recipeTitle
      : record.recipeName.replace(/_/g, ' ');

  const handleBackdropClick = useCallback(
    (e: React.MouseEvent<HTMLDivElement>) => {
      if (e.target === e.currentTarget) {
        onMinimize(boundSessionId);
      }
    },
    [boundSessionId, onMinimize]
  );

  // 仅当本会话浮层处于前台可见时响应顶层 Esc 保活收起
  useEffect(() => {
    if (!visible) return;
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape' && !e.defaultPrevented) {
        e.preventDefault();
        onMinimize(boundSessionId);
      }
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [visible, boundSessionId, onMinimize]);

  return (
    <div
      data-testid={`session-recipe-overlay-${boundSessionId}`}
      data-session-id={boundSessionId}
      data-recipe={record.recipeName}
      data-visible={visible ? 'true' : 'false'}
      hidden={!visible}
      role="dialog"
      aria-modal="true"
      aria-label={displayName}
      onClick={handleBackdropClick}
      className="ui-modal-backdrop ro-backdrop"
    >
      <div
        className="ui-modal-frame ro-frame"
        data-testid="session-recipe-overlay-frame"
        onClick={(e) => e.stopPropagation()}
      >
        <div className="ro-topbar" data-testid="session-recipe-overlay-topbar">
          <div className="ro-topbar-left">
            <Layers size={14} strokeWidth={1.7} className="ro-topbar-icon" aria-hidden="true" />
            <span className="ro-topbar-name" title={record.recipeName}>
              {displayName}
            </span>
            {record.slot && record.slot !== 'default' ? (
              <span className="ro-topbar-slot">{record.slot}</span>
            ) : null}
            <span
              className={`ro-status-chip ${sessionRunning ? 'is-busy' : 'is-bound'}`}
              data-testid="session-recipe-overlay-status"
            >
              <span className="ro-status-dot" aria-hidden="true" />
              <span>
                {sessionRunning
                  ? t('workbench.recipeOverlay.statusBusy')
                  : t('workbench.recipeOverlay.statusBound')}
              </span>
            </span>
          </div>

          <div className="ro-topbar-right">
            <span className="ro-kbd-hint" data-testid="session-recipe-overlay-kbd">
              {t('workbench.recipeOverlay.kbdHint')}
            </span>

            <button
              type="button"
              className="ro-icon-btn"
              data-testid="session-recipe-overlay-ask-btn"
              title={t('workbench.recipeOverlay.askTitle')}
              aria-label={t('workbench.recipeOverlay.askTitle')}
              disabled
            >
              <MessageSquarePlus size={14} strokeWidth={1.7} />
            </button>

            <button
              type="button"
              className="ro-icon-btn"
              data-testid="session-recipe-overlay-mic-btn"
              title={t('workbench.recipeOverlay.micTitle')}
              aria-label={t('workbench.recipeOverlay.micTitle')}
              disabled
            >
              <Mic size={14} strokeWidth={1.7} />
            </button>

            {onUpgradeToDesktop ? (
              <button
                type="button"
                className="ro-text-btn"
                data-testid="session-recipe-overlay-desktop-btn"
                title={t('workbench.recipeOverlay.upgradeDesktopTitle')}
                onClick={() => onUpgradeToDesktop(record.recipeName, record.slot)}
              >
                <Monitor size={13} strokeWidth={1.7} />
                <span>{t('workbench.recipeOverlay.upgradeDesktop')}</span>
              </button>
            ) : null}

            <button
              type="button"
              className="ro-icon-btn"
              data-testid="session-recipe-overlay-reload-btn"
              title={t('recipes.app.reload')}
              aria-label={t('recipes.app.reload')}
              onClick={() => setReloadKey((k) => k + 1)}
            >
              <RotateCw size={14} strokeWidth={1.6} />
            </button>

            <button
              type="button"
              className="ro-icon-btn"
              data-testid="session-recipe-overlay-minimize-btn"
              title={t('workbench.recipeOverlay.minimizeTitle')}
              aria-label={t('workbench.recipeOverlay.minimizeTitle')}
              onClick={() => onMinimize(boundSessionId)}
            >
              <Minimize2 size={14} strokeWidth={1.6} />
            </button>

            <button
              type="button"
              className="ro-icon-btn is-close"
              data-testid="session-recipe-overlay-close-btn"
              title={t('workbench.recipeOverlay.closeTitle')}
              aria-label={t('workbench.recipeOverlay.closeTitle')}
              onClick={() => onClose(boundSessionId)}
            >
              <X size={14} strokeWidth={1.7} />
            </button>
          </div>
        </div>

        <div className="ro-stage" data-testid="session-recipe-overlay-stage">
          <iframe
            ref={iframeRef}
            key={reloadKey}
            src={src}
            title={displayName}
            className="ro-iframe"
            data-testid="session-recipe-overlay-iframe"
          />
        </div>
      </div>
    </div>
  );
}
