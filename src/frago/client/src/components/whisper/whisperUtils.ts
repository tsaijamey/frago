/**
 * `frago whisper` 展示层纯工具函数（格式化、剪贴板降级复制、排序与受控错误码映射）。
 */

import type { TFunction } from 'i18next';
import { WhisperApiError } from '@/api/whisper';
import {
  getWhisperChannelPriorityTier,
  isWhisperTerminalState,
  type WhisperChannelProjection,
} from '@/ontology/readonlyProjection';

export function formatSasCode(code: string | null | undefined): string {
  const digits = String(code || '')
    .replace(/\D/g, '')
    .slice(0, 6);
  if (digits.length === 0) return '--- ---';
  if (digits.length <= 3) return digits;
  return `${digits.slice(0, 3)} ${digits.slice(3)}`;
}

export function cleanExpectedPeer(raw: string): string {
  return raw.trim().replace(/^@+/, '').replace(/\s+/g, '');
}

export function cleanInviteCiphertext(raw: string): string {
  return raw.replace(/\s+/g, '');
}

/** 识别用户是否误把 10 位远程协助码粘贴进好友邀请码输入框。 */
export function looksLikeRemoteAssistCode(raw: string): boolean {
  const cleaned = cleanInviteCiphertext(raw);
  return /^[A-Za-z0-9]{10}$/.test(cleaned) && !cleaned.toLowerCase().startsWith('fgw1_');
}

export function getFriendDisplayName(
  ch: WhisperChannelProjection,
  t: TFunction
): string {
  if (ch.friend_alias) return ch.friend_alias;
  if (ch.peer_profile?.display_name) return ch.peer_profile.display_name;
  if (ch.peer_login) return `@${ch.peer_login}`;
  if (ch.expected_peer) return t('whisper.rail.waitingPeer', { peer: ch.expected_peer });
  return t('whisper.rail.waitingOpen');
}

export function getFriendSpecialties(ch: WhisperChannelProjection): string[] {
  if (ch.friend_tags && ch.friend_tags.length > 0) return ch.friend_tags;
  if (ch.peer_profile?.specialties && ch.peer_profile.specialties.length > 0) {
    return ch.peer_profile.specialties;
  }
  return [];
}

/** 从 profile_card 文本解析结构化名片信息（与后端 format_profile_card_text 对齐）。 */
export function parseProfileCardBody(
  text: string,
  fallbackName = ''
): { displayName: string; specialties: string[]; bio: string } {
  let displayName = fallbackName;
  const specialties: string[] = [];
  const bioLines: string[] = [];
  for (const rawLine of text.split('\n')) {
    const line = rawLine.trim();
    if (!line) continue;
    if (/^(?:称呼|Name)\s*[：:]/i.test(line)) {
      displayName = line.replace(/^(?:称呼|Name)\s*[：:]\s*/i, '').trim() || displayName;
    } else if (/^(?:擅长|Specialties)\s*[：:]/i.test(line)) {
      const rest = line.replace(/^(?:擅长|Specialties)\s*[：:]\s*/i, '').trim();
      for (const part of rest.split(/[、,，/]+/)) {
        const cleaned = part.trim();
        if (cleaned && !specialties.includes(cleaned)) specialties.push(cleaned);
      }
    } else if (/^(?:简介|Bio)\s*[：:]/i.test(line)) {
      bioLines.push(line.replace(/^(?:简介|Bio)\s*[：:]\s*/i, '').trim());
    } else {
      bioLines.push(line);
    }
  }
  return {
    displayName,
    specialties: specialties.slice(0, 6),
    bio: bioLines.join('\n').trim(),
  };
}

/** 兼容 `http://` 非安全上下文的一键复制（优先 Clipboard API，降级隐藏 textarea + execCommand）。 */
export async function copyTextWithFallback(value: string): Promise<boolean> {
  if (!value) return false;
  try {
    if (typeof navigator !== 'undefined' && navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(value);
      return true;
    }
  } catch {
    // 降级到下方 textarea 复制
  }
  try {
    const ta = document.createElement('textarea');
    ta.value = value;
    ta.setAttribute('readonly', '');
    ta.style.position = 'fixed';
    ta.style.left = '-9999px';
    ta.style.top = '0';
    ta.style.opacity = '0';
    document.body.appendChild(ta);
    ta.focus();
    ta.select();
    const ok = document.execCommand('copy');
    document.body.removeChild(ta);
    return ok;
  } catch {
    return false;
  }
}

export function sortActiveChannels(
  channels: readonly WhisperChannelProjection[]
): WhisperChannelProjection[] {
  return channels
    .filter((ch) => !isWhisperTerminalState(ch.local_state))
    .sort((a, b) => {
      const tierDiff = getWhisperChannelPriorityTier(b) - getWhisperChannelPriorityTier(a);
      if (tierDiff !== 0) return tierDiff;
      const updDiff = (b.updated_at ?? 0) - (a.updated_at ?? 0);
      if (updDiff !== 0) return updDiff;
      return (b.created_at ?? 0) - (a.created_at ?? 0);
    });
}

export function sortArchiveChannels(
  channels: readonly WhisperChannelProjection[]
): WhisperChannelProjection[] {
  return channels
    .filter((ch) => isWhisperTerminalState(ch.local_state))
    .sort((a, b) => (b.updated_at ?? 0) - (a.updated_at ?? 0));
}

export function formatWhisperRelativeTime(
  unixSec: number | null | undefined,
  t: TFunction
): string {
  if (!unixSec || unixSec <= 0) return '';
  const diffSec = Math.max(0, Math.floor(Date.now() / 1000) - unixSec);
  if (diffSec < 60) return t('whisper.time.justNow');
  const mins = Math.floor(diffSec / 60);
  if (mins < 60) return t('whisper.time.minsAgo', { n: mins });
  const hours = Math.floor(mins / 60);
  if (hours < 24) return t('whisper.time.hoursAgo', { n: hours });
  const days = Math.floor(hours / 24);
  if (days < 7) return t('whisper.time.daysAgo', { n: days });
  const d = new Date(unixSec * 1000);
  const mm = String(d.getMonth() + 1).padStart(2, '0');
  const dd = String(d.getDate()).padStart(2, '0');
  return `${mm}-${dd}`;
}

export function formatWhisperClockTime(unixSec: number | null | undefined): string {
  if (!unixSec || unixSec <= 0) return '';
  const d = new Date(unixSec * 1000);
  const now = new Date();
  const hh = String(d.getHours()).padStart(2, '0');
  const mm = String(d.getMinutes()).padStart(2, '0');
  const sameDay =
    d.getFullYear() === now.getFullYear() &&
    d.getMonth() === now.getMonth() &&
    d.getDate() === now.getDate();
  if (sameDay) return `${hh}:${mm}`;
  const mon = String(d.getMonth() + 1).padStart(2, '0');
  const day = String(d.getDate()).padStart(2, '0');
  return `${mon}-${day} ${hh}:${mm}`;
}

export function formatWhisperExpiry(
  unixSec: number | null | undefined,
  t: TFunction
): string {
  if (!unixSec || unixSec <= 0) return '';
  const d = new Date(unixSec * 1000);
  const now = new Date();
  const hh = String(d.getHours()).padStart(2, '0');
  const mm = String(d.getMinutes()).padStart(2, '0');
  const todayStart = new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime();
  const targetDayStart = new Date(d.getFullYear(), d.getMonth(), d.getDate()).getTime();
  const dayDiff = Math.round((targetDayStart - todayStart) / 86_400_000);
  if (dayDiff === 0) return `${t('whisper.time.today')} ${hh}:${mm}`;
  if (dayDiff === 1) return `${t('whisper.time.tomorrow')} ${hh}:${mm}`;
  const mon = String(d.getMonth() + 1).padStart(2, '0');
  const day = String(d.getDate()).padStart(2, '0');
  return `${mon}-${day} ${hh}:${mm}`;
}

export function formatAuthSourceLabel(
  source: string | null | undefined,
  t: TFunction
): string {
  if (!source) return '';
  if (source === 'gh_cli') return t('whisper.auth.sourceGh');
  if (source === 'file') return t('whisper.auth.sourceFile');
  if (source.startsWith('env')) return t('whisper.auth.sourceEnv');
  return source;
}

/**
 * 严格按后端受控 `trouble` 枚举映射人类可读报错文案，绝不靠正则猜中文报错字眼。
 */
export function resolveWhisperErrorText(err: unknown, t: TFunction): string {
  if (err instanceof WhisperApiError) {
    switch (err.trouble) {
      case 'auth_required':
        return t('whisper.errors.authRequired');
      case 'auth_invalid':
        return t('whisper.errors.authInvalid');
      case 'fine_grained_pat':
        return t('whisper.errors.fineGrainedPat');
      case 'permission_denied':
        return t('whisper.errors.permissionDenied');
      case 'rate_limited':
        return t('whisper.errors.rateLimited');
      case 'gist_not_found':
        return t('whisper.errors.gistNotFound');
      case 'network_error':
        return t('whisper.errors.networkError');
      case 'crypto_error':
        return err.message || t('whisper.errors.cryptoError');
      case 'refused':
        return err.message || t('whisper.errors.refused');
    }
  }
  if (err instanceof Error && err.message) {
    return err.message;
  }
  return t('whisper.errors.refused');
}
