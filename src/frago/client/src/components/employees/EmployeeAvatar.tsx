/**
 * EmployeeAvatar — 统一的数字员工圆形头像组件（16 / 24 / 28 / 32 / 48 / 52 / 72px）。
 *
 * - 内置 Micah 头像经 `data:image/svg+xml;utf8,...` 放入 `<img>` 渲染，彻底隔离 SVG 内部 ID 碰撞；
 * - 本地上传的栅格图（PNG / JPEG / WebP）走同一套 `<img>` 圆形裁切与双主题描边管线；
 * - 订阅 `useDataStore` 中对应员工的最新 `avatar_resolved`，实现左栏 / 顶栏 / 员工卡片三处实时联动；
 * - 任何上传图加载失败（缺失 / 损坏 / 不可读）均经 `onError` 自动平稳回退至默认确定性 Micah 头像，绝不出现破图图标。
 */

import { useEffect, useMemo, useState, type MouseEvent, type ReactNode } from 'react';
import { useDataStore } from '@/stores/dataStore';
import {
  defaultAvatarSpec,
  generateMicahDataUri,
  resolvePresetAvatarUrl,
  type AvatarDraft,
  type EmployeeAvatarResolved,
} from '@/utils/employeeAvatar';

const API_BASE_URL = import.meta.env.VITE_API_URL || '';

export type AvatarSize = 16 | 18 | 20 | 22 | 24 | 28 | 32 | 40 | 48 | 52 | 64 | 72;

export type AvatarStatusBadge =
  | 'running'
  | 'waiting'
  | 'foryou'
  | 'error'
  | 'callback'
  | 'completed';

export interface EmployeeAvatarProps {
  employeeId: string;
  /** 显式传入的已解析头像；若 store 内已有最新更新则以 store 为准以实现全站三处即时同步。 */
  avatar?: EmployeeAvatarResolved | null;
  /** 弹窗内草稿实时预览（传入后跳过 store，直接渲染草稿）。 */
  previewDraft?: AvatarDraft | null;
  size?: AvatarSize;
  statusBadge?: AvatarStatusBadge | null;
  statusLabel?: string;
  /** 可选：与左栏状态信号点对齐的无障碍属性（替代重复圆点）。 */
  statusSignal?: 'pending' | 'running' | 'done';
  statusTestId?: string;
  asButton?: boolean;
  onClick?: (e: MouseEvent<HTMLButtonElement>) => void;
  title?: string;
  ariaLabel?: string;
  className?: string;
  testId?: string;
  overlay?: ReactNode;
}

function resolveUploadUrl(rawUrl: string): string {
  if (!rawUrl) return '';
  if (
    rawUrl.startsWith('data:') ||
    rawUrl.startsWith('blob:') ||
    rawUrl.startsWith('http://') ||
    rawUrl.startsWith('https://')
  ) {
    return rawUrl;
  }
  return `${API_BASE_URL}${rawUrl}`;
}

export interface DefaultSessionAvatarProps {
  size?: AvatarSize;
  statusBadge?: AvatarStatusBadge | null;
  statusLabel?: string;
  /** 可选：与左栏状态信号点对齐的无障碍属性（替代重复圆点）。 */
  statusSignal?: 'pending' | 'running' | 'done';
  statusTestId?: string;
  title?: string;
  className?: string;
  testId?: string;
}

/**
 * DefaultSessionAvatar — 无数字员工会话的 24px 中性默认圆章（事项 A · PM-SPEC-20261225-SESSION-AVATAR-CHANNEL-FOLD）。
 *
 * - 采用 12×12 单线极简对话符号（不用人物脸谱，不用五色内核图标），复用双主题 `--av-bg` / `--av-ring`；
 * - 复用同源 8.5px `.emp-av-st` 状态角标与动态镂空环；
 * - 渲染为静态 `<span>`：点击事件直接冒泡选中该会话行，绝不触发单员工筛选。
 */
export function DefaultSessionAvatar({
  size = 24,
  statusBadge = null,
  statusLabel,
  statusSignal,
  statusTestId,
  title,
  className = '',
  testId,
}: DefaultSessionAvatarProps) {
  const rootCls = `emp-av emp-av-${size} is-default-sess ${className}`.trim();
  const rootSizeStyle = {
    width: size,
    height: size,
    minWidth: size,
    minHeight: size,
    maxWidth: size,
    maxHeight: size,
  };

  return (
    <span
      className={rootCls}
      style={rootSizeStyle}
      title={title}
      data-testid={testId}
      data-default-session-avatar="true"
      aria-hidden={statusSignal ? undefined : 'true'}
    >
      <svg
        className="sess-av-glyph"
        viewBox="0 0 12 12"
        fill="none"
        stroke="currentColor"
        strokeWidth="1.35"
        strokeLinecap="round"
        strokeLinejoin="round"
        aria-hidden="true"
      >
        <path d="M3.2 2h5.6A1.5 1.5 0 0 1 10.3 3.5v3.3a1.5 1.5 0 0 1-1.5 1.5H5.2L2.8 10.1V8.3H3.2A1.5 1.5 0 0 1 1.7 6.8V3.5A1.5 1.5 0 0 1 3.2 2Z" />
        <path d="M4.2 5.15h3.6" strokeWidth="1.25" />
      </svg>
      {statusBadge ? (
        <span
          className={`emp-av-st st-${statusBadge}`}
          data-testid={statusTestId ?? (testId ? `${testId}-status` : undefined)}
          data-status-badge={statusBadge}
          data-signal={statusSignal}
          role={statusSignal ? 'img' : undefined}
          aria-label={statusSignal ? statusLabel : undefined}
          title={statusLabel}
          aria-hidden={statusSignal ? undefined : 'true'}
        />
      ) : null}
    </span>
  );
}

export default function EmployeeAvatar({
  employeeId,
  avatar = null,
  previewDraft = null,
  size = 24,
  statusBadge = null,
  statusLabel,
  statusSignal,
  statusTestId,
  asButton = false,
  onClick,
  title,
  ariaLabel,
  className = '',
  testId,
  overlay,
}: EmployeeAvatarProps) {
  // 订阅 store 中该员工的最新头像解析态：弹窗保存后全站三处无需刷新即可毫秒级同步。
  const storeAvatar = useDataStore((state) => {
    if (previewDraft) return null;
    const found = state.employees?.find((e) => e.member_post_id === employeeId);
    return found?.avatar_resolved ?? null;
  });

  const effectiveResolved = storeAvatar ?? avatar;

  const fallbackMicahUri = useMemo(() => {
    const def = defaultAvatarSpec(employeeId);
    return generateMicahDataUri(def.seed, def.bg_color);
  }, [employeeId]);

  const computed = useMemo(() => {
    if (previewDraft) {
      if (previewDraft.kind === 'upload') {
        if (previewDraft.dataUrl) {
          return {
            src: resolveUploadUrl(previewDraft.dataUrl),
            kind: 'upload' as const,
            isRaster: true,
          };
        }
        return {
          src: fallbackMicahUri,
          kind: 'default' as const,
          isRaster: false,
        };
      }
      if (previewDraft.kind === 'preset') {
        const presetSrc =
          previewDraft.presetUrl ||
          resolvePresetAvatarUrl(previewDraft.packId, previewDraft.avatarId);
        if (presetSrc) {
          return {
            src: resolveUploadUrl(presetSrc),
            kind: 'preset' as const,
            isRaster: true,
          };
        }
        return {
          src: fallbackMicahUri,
          kind: 'default' as const,
          isRaster: false,
        };
      }
      return {
        src: generateMicahDataUri(previewDraft.seed, previewDraft.bgColor),
        kind: previewDraft.kind,
        isRaster: false,
      };
    }

    if (
      effectiveResolved &&
      effectiveResolved.effective_kind === 'upload' &&
      effectiveResolved.upload_url
    ) {
      return {
        src: resolveUploadUrl(effectiveResolved.upload_url),
        kind: 'upload' as const,
        isRaster: true,
      };
    }

    if (effectiveResolved && effectiveResolved.effective_kind === 'preset') {
      const presetSrc =
        effectiveResolved.preset_url ||
        resolvePresetAvatarUrl(effectiveResolved.pack_id, effectiveResolved.avatar_id);
      if (presetSrc) {
        return {
          src: resolveUploadUrl(presetSrc),
          kind: 'preset' as const,
          isRaster: true,
        };
      }
    }

    if (effectiveResolved && effectiveResolved.seed) {
      return {
        src: generateMicahDataUri(
          effectiveResolved.seed,
          effectiveResolved.bg_color || defaultAvatarSpec(employeeId).bg_color
        ),
        kind: effectiveResolved.effective_kind,
        isRaster: false,
      };
    }

    return {
      src: fallbackMicahUri,
      kind: 'default' as const,
      isRaster: false,
    };
  }, [previewDraft, effectiveResolved, employeeId, fallbackMicahUri]);

  const [rasterFailed, setRasterFailed] = useState(false);

  // 每当源 URL 变动时重置错误回退态，确保重新选图/上传有效图后立刻恢复显示。
  useEffect(() => {
    setRasterFailed(false);
  }, [computed.src]);

  const imgSrc = computed.isRaster && rasterFailed ? fallbackMicahUri : computed.src;
  const effectiveKind = computed.isRaster && rasterFailed ? 'default' : computed.kind;

  const rootCls = `emp-av emp-av-${size} ${className}`.trim();
  const rootSizeStyle = {
    width: size,
    height: size,
    minWidth: size,
    minHeight: size,
    maxWidth: size,
    maxHeight: size,
  };

  const inner = (
    <>
      <img
        className="emp-av-img"
        src={imgSrc}
        alt={ariaLabel || title || employeeId}
        width={size}
        height={size}
        style={{ width: size, height: size, maxWidth: '100%', maxHeight: '100%' }}
        draggable={false}
        onError={() => {
          if (computed.isRaster && !rasterFailed) {
            setRasterFailed(true);
          }
        }}
      />
      {statusBadge ? (
        <span
          className={`emp-av-st st-${statusBadge}`}
          data-testid={statusTestId ?? (testId ? `${testId}-status` : undefined)}
          data-status-badge={statusBadge}
          data-signal={statusSignal}
          role={statusSignal ? 'img' : undefined}
          aria-label={statusSignal ? statusLabel : undefined}
          title={statusLabel}
          aria-hidden={statusSignal ? undefined : 'true'}
        />
      ) : null}
      {overlay}
    </>
  );

  if (asButton) {
    return (
      <button
        type="button"
        className={rootCls}
        style={rootSizeStyle}
        onClick={onClick}
        title={title}
        aria-label={ariaLabel || title || employeeId}
        data-testid={testId}
        data-avatar-kind={effectiveKind}
        data-avatar-fallback={
          rasterFailed
            ? 'client-error'
            : effectiveResolved?.fallback_reason || undefined
        }
      >
        {inner}
      </button>
    );
  }

  return (
    <span
      className={rootCls}
      style={rootSizeStyle}
      title={title}
      aria-label={ariaLabel}
      data-testid={testId}
      data-avatar-kind={effectiveKind}
      data-avatar-fallback={
        rasterFailed
          ? 'client-error'
          : effectiveResolved?.fallback_reason || undefined
      }
    >
      {inner}
    </span>
  );
}
