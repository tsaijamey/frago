/**
 * OsV2MoreToolsPopover — 顶栏「更多工具」统一收口浮层（P1-6）。
 *
 * 收口内容（100% 真数据）：
 * 1. 扩展空间：虚拟桌面（DesktopPage）、结对协作（VibeTeamingPage）；
 * 2. 系统工具：环境检查（EnvironmentModal + 告警计数）、tmux 会话清理（TmuxSessionsModal + 实时计数）；
 * 3. Claude 订阅额度条（useClaudeUsage，>= 80% 告警橙）。
 */

import { useEffect, useRef } from 'react';
import { createPortal } from 'react-dom';
import { useTranslation } from 'react-i18next';
import { Gauge, Loader2, Monitor, ScreenShare, Terminal } from 'lucide-react';
import type { ClaudeUsage, ClaudeUsageBucket } from '@/types/api';

export interface OsV2MoreToolsPopoverProps {
  open: boolean;
  anchorRect: DOMRect | null;
  onClose: () => void;
  onOpenDesktop: () => void;
  onOpenVibeTeaming: () => void;
  onOpenEnvironment: () => void;
  onOpenTmux: () => void;
  envAttentionCount: number;
  envUpgrading: boolean;
  tmuxTotal: number;
  tmuxMemoryMb: number;
  claudeUsage: ClaudeUsage | null;
}

export default function OsV2MoreToolsPopover({
  open,
  anchorRect,
  onClose,
  onOpenDesktop,
  onOpenVibeTeaming,
  onOpenEnvironment,
  onOpenTmux,
  envAttentionCount,
  envUpgrading,
  tmuxTotal,
  tmuxMemoryMb,
  claudeUsage,
}: OsV2MoreToolsPopoverProps) {
  const { t } = useTranslation();
  const popRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    if (!open) return;
    const onPointerDown = (e: MouseEvent) => {
      if (popRef.current && !popRef.current.contains(e.target as Node)) {
        onClose();
      }
    };
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape') onClose();
    };
    document.addEventListener('mousedown', onPointerDown);
    document.addEventListener('keydown', onKeyDown);
    return () => {
      document.removeEventListener('mousedown', onPointerDown);
      document.removeEventListener('keydown', onKeyDown);
    };
  }, [open, onClose]);

  if (!open) return null;

  const usageRows: Array<{ key: string; name: string; bucket: ClaudeUsageBucket }> = [];
  if (claudeUsage?.available && !claudeUsage.disabled) {
    if (claudeUsage.week_model) {
      usageRows.push({
        key: 'week_model',
        name: claudeUsage.week_model.label ?? t('sidebar.usage.weekModel'),
        bucket: claudeUsage.week_model,
      });
    }
    if (claudeUsage.week_all) {
      usageRows.push({
        key: 'week_all',
        name: t('sidebar.usage.weekAll'),
        bucket: claudeUsage.week_all,
      });
    }
    if (claudeUsage.session) {
      usageRows.push({
        key: 'session',
        name: t('sidebar.usage.session'),
        bucket: claudeUsage.session,
      });
    }
  }

  const top = anchorRect ? anchorRect.bottom + 8 : 56;
  const right = anchorRect ? Math.max(16, window.innerWidth - anchorRect.right) : 24;

  return createPortal(
    <div
      ref={popRef}
      className="v2-popover"
      style={{ top, right }}
      role="menu"
      data-testid="v2-more-tools-popover"
    >
      <div className="v2-pop-section-label">{t('osV2.more.spacesTitle')}</div>
      <button
        type="button"
        className="v2-pop-item"
        data-testid="v2-more-desktop"
        onClick={() => {
          onClose();
          onOpenDesktop();
        }}
      >
        <span className="v2-pop-item-left">
          <Monitor size={15} strokeWidth={1.6} />
          <span>{t('osV2.more.desktop')}</span>
        </span>
      </button>

      <button
        type="button"
        className="v2-pop-item"
        data-testid="v2-more-vibe-teaming"
        onClick={() => {
          onClose();
          onOpenVibeTeaming();
        }}
      >
        <span className="v2-pop-item-left">
          <ScreenShare size={15} strokeWidth={1.6} />
          <span>{t('osV2.more.vibeTeaming')}</span>
        </span>
      </button>

      <div className="v2-pop-divider" />
      <div className="v2-pop-section-label">{t('osV2.more.toolsTitle')}</div>

      <button
        type="button"
        className="v2-pop-item"
        data-testid="v2-more-environment"
        onClick={() => {
          onClose();
          onOpenEnvironment();
        }}
      >
        <span className="v2-pop-item-left">
          {envUpgrading ? (
            <Loader2 size={15} strokeWidth={1.6} className="cs-spin" />
          ) : (
            <Gauge size={15} strokeWidth={1.6} />
          )}
          <span>{t('osV2.more.environment')}</span>
        </span>
        {envAttentionCount > 0 ? (
          <span className="v2-badge amber">{envAttentionCount}</span>
        ) : null}
      </button>

      <button
        type="button"
        className="v2-pop-item"
        data-testid="v2-more-tmux"
        onClick={() => {
          onClose();
          onOpenTmux();
        }}
      >
        <span className="v2-pop-item-left">
          <Terminal size={15} strokeWidth={1.6} />
          <span>{t('osV2.more.tmux')}</span>
        </span>
        <span className="v2-badge" title={`${tmuxMemoryMb} MB`}>
          {tmuxTotal}
        </span>
      </button>

      {usageRows.length > 0 ? (
        <>
          <div className="v2-pop-divider" />
          <div className="v2-pop-section-label">{t('osV2.more.usageTitle')}</div>
          {usageRows.map((row) => {
            const pct = Math.min(100, Math.max(0, row.bucket.percent));
            const hot = row.bucket.percent >= 80;
            return (
              <div key={row.key} className="v2-usage-row">
                <div className="v2-usage-top">
                  <span>{row.name}</span>
                  <span style={{ color: hot ? 'var(--v2-amber)' : undefined }}>
                    {row.bucket.percent}%
                  </span>
                </div>
                <div className="v2-usage-track">
                  <div
                    className={`v2-usage-fill ${hot ? 'warn' : ''}`}
                    style={{ width: `${Math.max(pct, 1)}%` }}
                  />
                </div>
              </div>
            );
          })}
        </>
      ) : null}
    </div>,
    document.body
  );
}
