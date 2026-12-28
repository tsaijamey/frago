/**
 * sessionViewedAt — 浏览器本地阅读水位线工具（严格归属 BrowserLedgerStore 作用域）。
 *
 * 严格遵循零第二真源红线（PM-RELEASE-20261228-OS2-MENU-CREW-L2-1）：
 * - 仅记录浏览器端个人阅读时间 `{ [session_id]: viewedAtMs }`，绝不存储或覆写服务端会话状态；
 * - 未读交付青点由纯函数比对 `deliveryTs > lastViewedAt` 动态派生，点进 L3 会话即推进消点；
 * - 独立 LRU 上限 500 条，任何时刻清空均可无损降级，不污染服务端真源。
 */

export const SESSION_VIEWED_AT_STORAGE_KEY = 'frago-v2-session-viewed-at';
const MAX_TRACKED_SESSIONS = 500;

export function readSessionViewedAtMap(): Record<string, number> {
  if (typeof window === 'undefined') return {};
  try {
    const raw = window.localStorage.getItem(SESSION_VIEWED_AT_STORAGE_KEY);
    if (!raw) return {};
    const parsed = JSON.parse(raw) as unknown;
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) return {};
    const out: Record<string, number> = {};
    for (const [k, v] of Object.entries(parsed)) {
      if (typeof k === 'string' && k && typeof v === 'number' && Number.isFinite(v) && v > 0) {
        out[k] = v;
      }
    }
    return out;
  } catch {
    return {};
  }
}

export function markSessionViewedLocal(
  sessionId: string,
  viewedAtMs = Date.now()
): Record<string, number> {
  const sid = sessionId.trim();
  const current = readSessionViewedAtMap();
  if (!sid) return current;
  const stamp =
    typeof viewedAtMs === 'number' && Number.isFinite(viewedAtMs) && viewedAtMs > 0
      ? viewedAtMs
      : Date.now();
  const next: Record<string, number> = {
    ...current,
    [sid]: Math.max(current[sid] ?? 0, stamp),
  };
  const entries = Object.entries(next)
    .sort((a, b) => b[1] - a[1])
    .slice(0, MAX_TRACKED_SESSIONS);
  const trimmed = Object.fromEntries(entries);
  if (typeof window !== 'undefined') {
    try {
      window.localStorage.setItem(SESSION_VIEWED_AT_STORAGE_KEY, JSON.stringify(trimmed));
    } catch {
      // 隐私模式或配额满时静默降级纯内存
    }
  }
  return trimmed;
}

/**
 * 合并 BrowserLedgerStore 内存账本中已真实查看过（viewedDayKey !== null）的时间戳
 * 与 localStorage 同步镜像，确保刷新与跨页切换零闪烁。
 */
export function mergeSessionViewedAtMaps(
  localMap: Readonly<Record<string, number>>,
  ledgerSessionsById: Readonly<
    Record<string, { viewedDayKey?: string | null; lastViewedAt?: number }>
  >
): Record<string, number> {
  const merged: Record<string, number> = { ...localMap };
  for (const [sid, entry] of Object.entries(ledgerSessionsById)) {
    if (
      entry &&
      entry.viewedDayKey &&
      typeof entry.lastViewedAt === 'number' &&
      Number.isFinite(entry.lastViewedAt) &&
      entry.lastViewedAt > 0
    ) {
      merged[sid] = Math.max(merged[sid] ?? 0, entry.lastViewedAt);
    }
  }
  return merged;
}
