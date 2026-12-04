/**
 * 统一的自动更新状态解析与可选 URL 验收预览助手。
 *
 * 日常运行时完全读取服务端推送的真实 `updateStatus`；仅当地址栏显式携带
 * `?update=downloading|ready|modal-safe|modal-busy|restarting` 参数时，
 * 返回对应四态演示数据用于真实浏览器视觉验收，对正常用户零影响。
 */

import type { RestartImpactResponse, UpdateStatus } from '@/types/api';

export type AutoUpdatePreviewMode =
  | 'downloading'
  | 'ready'
  | 'modal-safe'
  | 'modal-busy'
  | 'restarting';

export interface AutoUpdatePreviewConfig {
  mode: AutoUpdatePreviewMode;
  status: UpdateStatus;
  openModal: boolean;
  bannerDismissed: boolean;
  impact: RestartImpactResponse;
}

const VALID_MODES = new Set<string>([
  'downloading',
  'ready',
  'modal-safe',
  'modal-busy',
  'restarting',
]);

export function formatVersionTag(ver: string | null | undefined): string {
  if (!ver) return '';
  return ver.startsWith('v') ? ver : `v${ver}`;
}

export function getAutoUpdatePreview(): AutoUpdatePreviewConfig | null {
  if (typeof window === 'undefined') return null;
  const params = new URLSearchParams(window.location.search);
  const rawMode = params.get('update');
  if (!rawMode || !VALID_MODES.has(rawMode)) return null;

  const mode = rawMode as AutoUpdatePreviewMode;
  const pctRaw = Number.parseInt(params.get('update_pct') || '48', 10);
  const pct = Number.isFinite(pctRaw) ? Math.min(100, Math.max(1, pctRaw)) : 48;
  const bannerDismissed = params.get('update_banner') === '0';

  const baseStatus: UpdateStatus = {
    status: 'idle',
    progress: 0,
    message: '',
    error: null,
    current_version: '1.5.123',
    target_version: '1.5.125',
    installed_version: '1.5.125',
    auto_update_eligible: true,
    eligibility_reason: 'eligible',
    silent_failure: false,
  };

  if (mode === 'downloading') {
    baseStatus.status = 'downloading';
    baseStatus.progress = pct;
    baseStatus.installed_version = null;
  } else if (mode === 'restarting') {
    baseStatus.status = 'restarting';
    baseStatus.progress = 100;
  } else {
    baseStatus.status = 'ready_to_restart';
    baseStatus.progress = 100;
  }

  const safeImpact: RestartImpactResponse = {
    can_restart: true,
    has_blocking_tasks: false,
    blocking_count: 0,
    running_recipes: [],
    active_schedules: [],
    active_upgrades: [],
    running_daemons: [],
    tmux_sessions_count: 3,
  };

  const busyImpact: RestartImpactResponse = {
    can_restart: true,
    has_blocking_tasks: true,
    blocking_count: 2,
    running_recipes: [
      {
        id: 'exec-preview-1',
        name: 'a_stock_dma_signal_engine',
        elapsed_seconds: 102,
      },
    ],
    active_schedules: [
      {
        id: 'sched-preview-1',
        name: '每日盘后复盘汇总',
      },
    ],
    active_upgrades: [],
    running_daemons: [
      {
        name: '飞书机器人消息流',
        recipe: 'feishu_bot_daemon',
        pid: 48210,
      },
    ],
    tmux_sessions_count: 3,
  };

  return {
    mode,
    status: baseStatus,
    openModal: mode === 'modal-safe' || mode === 'modal-busy',
    bannerDismissed,
    impact: mode === 'modal-busy' ? busyImpact : safeImpact,
  };
}
