/**
 * uiVersionStore — Frago WebUI 1.0 ↔ Frago OS 2.0 界面版本与 2.0 氛围背景预设状态。
 *
 * 纯前端 UI 表现层状态，不改动后端接口、不污染前端本体 `client-ontology.json`：
 * 1. 默认版本为 `'v1'`（保障既有用户升级零惊吓），可通过侧栏入口或 `?ui=v2` 丝滑切入 2.0；
 * 2. 支持同步解析 `window.location.search` 与 Hash 查询串（如 `#/employees?ui=v2`）；
 * 3. 与 `document.documentElement[data-ui-version]` / `[data-v2-bg]` 实时对齐，配合 `index.html`
 *    首帧内联脚本彻底消除冷启动闪烁。
 */

import { create } from 'zustand';

export type UiVersion = 'v1' | 'v2';

export type V2BgPreset = 'aurora' | 'prism' | 'nebula' | 'minimal';

export const UI_VERSION_STORAGE_KEY = 'frago-ui-version';
export const V2_BG_PRESET_STORAGE_KEY = 'frago-v2-bg-preset';

export const DEFAULT_UI_VERSION: UiVersion = 'v1';
export const DEFAULT_V2_BG_PRESET: V2BgPreset = 'aurora';

const BG_PRESET_ALIASES: Record<string, V2BgPreset> = {
  aurora: 'aurora',
  'aurora-slate': 'aurora',
  prism: 'prism',
  'twilight-prism': 'prism',
  nebula: 'nebula',
  'forest-nebula': 'nebula',
  minimal: 'minimal',
  'serene-pure': 'minimal',
};

export function normalizeUiVersion(raw: string | null | undefined): UiVersion | null {
  if (!raw) return null;
  const clean = raw.trim().toLowerCase();
  if (clean === 'v1' || clean === '1' || clean === '1.0') return 'v1';
  if (clean === 'v2' || clean === '2' || clean === '2.0') return 'v2';
  return null;
}

export function normalizeV2BgPreset(raw: string | null | undefined): V2BgPreset | null {
  if (!raw) return null;
  const clean = raw.trim().toLowerCase();
  return BG_PRESET_ALIASES[clean] ?? null;
}

export interface LocationUiOverrides {
  ui: UiVersion | null;
  bg: V2BgPreset | null;
  persist: boolean;
}

/**
 * 从 URL 查询串与 Hash 查询串（如 `/?ui=v2#/employees` 或 `/#/settings?tab=models&ui=v2`）
 * 读取显式指定的 UI 版本与 2.0 背景预设。
 */
export function parseUiOverridesFromLocation(
  search?: string,
  hash?: string
): LocationUiOverrides {
  const rawSearch =
    search !== undefined
      ? search
      : typeof window !== 'undefined'
        ? window.location.search
        : '';
  const rawHash =
    hash !== undefined
      ? hash
      : typeof window !== 'undefined'
        ? window.location.hash
        : '';

  const sp = new URLSearchParams(rawSearch.startsWith('?') ? rawSearch.slice(1) : rawSearch);
  const hashQIdx = rawHash.indexOf('?');
  const hashSp = hashQIdx >= 0 ? new URLSearchParams(rawHash.slice(hashQIdx + 1)) : null;

  const uiRaw = sp.get('ui') ?? hashSp?.get('ui') ?? null;
  const bgRaw = sp.get('bg') ?? hashSp?.get('bg') ?? null;
  const persistRaw = sp.get('persist') ?? hashSp?.get('persist') ?? null;

  return {
    ui: normalizeUiVersion(uiRaw),
    bg: normalizeV2BgPreset(bgRaw),
    persist: persistRaw !== '0' && persistRaw !== 'false',
  };
}

function safeReadStorage(key: string): string | null {
  try {
    if (typeof localStorage === 'undefined') return null;
    return localStorage.getItem(key);
  } catch {
    return null;
  }
}

function safeWriteStorage(key: string, value: string): void {
  try {
    if (typeof localStorage === 'undefined') return;
    localStorage.setItem(key, value);
  } catch {
    // 忽略无痕模式/受限环境的 localStorage 写错误
  }
}

export function applyUiVersionDom(version: UiVersion): void {
  if (typeof document === 'undefined') return;
  document.documentElement.setAttribute('data-ui-version', version);
}

export function applyV2BgPresetDom(preset: V2BgPreset): void {
  if (typeof document === 'undefined') return;
  document.documentElement.setAttribute('data-v2-bg', preset);
}

export function resolveInitialUiState(): {
  uiVersion: UiVersion;
  v2BgPreset: V2BgPreset;
} {
  const overrides = parseUiOverridesFromLocation();
  const storedUi = normalizeUiVersion(safeReadStorage(UI_VERSION_STORAGE_KEY));
  const storedBg = normalizeV2BgPreset(safeReadStorage(V2_BG_PRESET_STORAGE_KEY));

  const uiVersion = overrides.ui ?? storedUi ?? DEFAULT_UI_VERSION;
  const v2BgPreset = overrides.bg ?? storedBg ?? DEFAULT_V2_BG_PRESET;

  if (overrides.ui && overrides.persist) {
    safeWriteStorage(UI_VERSION_STORAGE_KEY, uiVersion);
  }
  if (overrides.bg && overrides.persist) {
    safeWriteStorage(V2_BG_PRESET_STORAGE_KEY, v2BgPreset);
  }

  applyUiVersionDom(uiVersion);
  applyV2BgPresetDom(v2BgPreset);

  return { uiVersion, v2BgPreset };
}

export interface RawLocationUiParams {
  ui: string | null;
  bg: string | null;
}

/**
 * 读取 URL 查询串与 Hash 查询串中的原始 `ui=` / `bg=` 参数值，供变更比对避免重复消费静态残留。
 */
export function readRawLocationUiParams(
  search?: string,
  hash?: string
): RawLocationUiParams {
  const rawSearch =
    search !== undefined
      ? search
      : typeof window !== 'undefined'
        ? window.location.search
        : '';
  const rawHash =
    hash !== undefined
      ? hash
      : typeof window !== 'undefined'
        ? window.location.hash
        : '';

  const sp = new URLSearchParams(rawSearch.startsWith('?') ? rawSearch.slice(1) : rawSearch);
  const hashQIdx = rawHash.indexOf('?');
  const hashSp = hashQIdx >= 0 ? new URLSearchParams(rawHash.slice(hashQIdx + 1)) : null;

  return {
    ui: sp.get('ui') ?? hashSp?.get('ui') ?? null,
    bg: sp.get('bg') ?? hashSp?.get('bg') ?? null,
  };
}

/**
 * 使用 `history.replaceState` 清理 `location.search` 与 Hash 查询串中的残留 `ui=` / `bg=` 参数，
 * 避免用户切版后在后续路由切换触发 `hashchange`/`popstate` 时被静态残留参数弹回锁死。
 */
export function cleanupLocationUiParam(paramName: 'ui' | 'bg'): void {
  if (typeof window === 'undefined' || !window.history?.replaceState) return;
  const { pathname, search, hash } = window.location;
  let changed = false;

  let nextSearch = search;
  if (search) {
    const sp = new URLSearchParams(search.startsWith('?') ? search.slice(1) : search);
    if (sp.has(paramName)) {
      sp.delete(paramName);
      const qs = sp.toString();
      nextSearch = qs ? `?${qs}` : '';
      changed = true;
    }
  }

  let nextHash = hash;
  const qIdx = hash.indexOf('?');
  if (qIdx >= 0) {
    const hashBase = hash.slice(0, qIdx);
    const hashSp = new URLSearchParams(hash.slice(qIdx + 1));
    if (hashSp.has(paramName)) {
      hashSp.delete(paramName);
      const hqs = hashSp.toString();
      nextHash = hqs ? `${hashBase}?${hqs}` : hashBase;
      changed = true;
    }
  }

  if (changed) {
    try {
      window.history.replaceState(window.history.state, '', `${pathname}${nextSearch}${nextHash}`);
    } catch {
      // 忽略受限环境下的 history 写异常
    }
  }
}

export interface UiVersionState {
  uiVersion: UiVersion;
  v2BgPreset: V2BgPreset;
  setUiVersion: (
    version: UiVersion,
    opts?: { persist?: boolean; fromLocation?: boolean }
  ) => void;
  setV2BgPreset: (
    preset: V2BgPreset,
    opts?: { persist?: boolean; fromLocation?: boolean }
  ) => void;
  syncFromLocation: (opts?: { applyUi?: boolean; applyBg?: boolean }) => void;
}

const initialState = resolveInitialUiState();

export const useUiVersionStore = create<UiVersionState>((set, get) => ({
  uiVersion: initialState.uiVersion,
  v2BgPreset: initialState.v2BgPreset,

  setUiVersion: (version, opts) => {
    const persist = opts?.persist ?? true;
    applyUiVersionDom(version);
    if (persist) {
      safeWriteStorage(UI_VERSION_STORAGE_KEY, version);
    }
    if (!opts?.fromLocation) {
      cleanupLocationUiParam('ui');
    }
    if (get().uiVersion !== version) {
      set({ uiVersion: version });
    }
  },

  setV2BgPreset: (preset, opts) => {
    const normalized = normalizeV2BgPreset(preset) ?? DEFAULT_V2_BG_PRESET;
    const persist = opts?.persist ?? true;
    applyV2BgPresetDom(normalized);
    if (persist) {
      safeWriteStorage(V2_BG_PRESET_STORAGE_KEY, normalized);
    }
    if (!opts?.fromLocation) {
      cleanupLocationUiParam('bg');
    }
    if (get().v2BgPreset !== normalized) {
      set({ v2BgPreset: normalized });
    }
  },

  syncFromLocation: (opts) => {
    const applyUi = opts?.applyUi ?? true;
    const applyBg = opts?.applyBg ?? true;
    const overrides = parseUiOverridesFromLocation();
    if (applyUi && overrides.ui) {
      get().setUiVersion(overrides.ui, { persist: overrides.persist, fromLocation: true });
    }
    if (applyBg && overrides.bg) {
      get().setV2BgPreset(overrides.bg, { persist: overrides.persist, fromLocation: true });
    }
  },
}));
