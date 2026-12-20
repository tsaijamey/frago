/**
 * Appearance Settings Component
 *
 * Interface language, and the language agents reply in. The "behavior" card that used to sit below it held three
 * switches — show system status, confirm on exit, auto-scroll output — carried
 * over from when frago ran as a desktop app. Every one of them saved and read
 * back correctly and changed nothing: their twenty-seven references across the
 * server were all schema and request mapping, with no consumer anywhere. There
 * is no status bar to show CPU in and no window to confirm closing, so they were
 * three levers wired to nothing, and the whole card is gone.
 */

import { useTranslation } from 'react-i18next';
import { useAppStore } from '@/stores/appStore';
import {
  useUiVersionStore,
  type UiVersion,
  type V2BgPreset,
} from '@/stores/uiVersionStore';
import type { AgentLanguage, Language } from '@/types/pywebview';

// Each language is named in itself, so whoever reads it can find their own.
const AGENT_LANGUAGES: { value: Exclude<AgentLanguage, ''>; name: string }[] = [
  { value: 'en', name: 'English' },
  { value: 'zh-Hans', name: '简体中文' },
  { value: 'zh-Hant', name: '繁體中文' },
  { value: 'de', name: 'Deutsch' },
  { value: 'fr', name: 'Français' },
  { value: 'es', name: 'Español' },
  { value: 'ja', name: '日本語' },
];

// Left unchosen, agents follow the interface language (see agent_language.py).
const FOLLOW_INTERFACE: Record<Language, Exclude<AgentLanguage, ''>> = {
  en: 'en',
  zh: 'zh-Hans',
};

const V2_BG_PRESETS: Array<{ id: V2BgPreset; labelKey: string }> = [
  { id: 'aurora', labelKey: 'osV2.appearance.bgAurora' },
  { id: 'prism', labelKey: 'osV2.appearance.bgPrism' },
  { id: 'nebula', labelKey: 'osV2.appearance.bgNebula' },
  { id: 'minimal', labelKey: 'osV2.appearance.bgMinimal' },
];

export default function AppearanceSettings() {
  const { t } = useTranslation();
  const { config, setLanguage, setTheme, updateConfig } = useAppStore();
  const uiVersion = useUiVersionStore((s) => s.uiVersion);
  const v2BgPreset = useUiVersionStore((s) => s.v2BgPreset);
  const setUiVersion = useUiVersionStore((s) => s.setUiVersion);
  const setV2BgPreset = useUiVersionStore((s) => s.setV2BgPreset);

  if (!config) {
    return (
      <div className="text-[var(--text-muted)] text-center py-8">
        {t('common.loadingConfiguration')}
      </div>
    );
  }

  const handleLanguageChange = (e: React.ChangeEvent<HTMLSelectElement>) => {
    setLanguage(e.target.value as Language);
  };

  const handleAgentLanguageChange = (e: React.ChangeEvent<HTMLSelectElement>) => {
    updateConfig({ agent_language: e.target.value as AgentLanguage });
  };

  const followed = FOLLOW_INTERFACE[config.language || 'en'];
  const followedName = AGENT_LANGUAGES.find((l) => l.value === followed)?.name ?? 'English';
  const pinnedLang = config.agent_language || '';
  const currentTheme = config.theme === 'light' ? 'light' : 'dark';

  return (
    <div className="s-card">
      <div className="ssec">
        <div className="srow" style={{ paddingTop: 2 }}>
          <div className="l">
            <div className="t">{t('settings.appearance.language')}</div>
            <div className="d">{t('settings.appearance.languageDesc')}</div>
          </div>
          <select
            id="language-select"
            value={config.language || 'en'}
            onChange={handleLanguageChange}
            className="sselect"
            aria-label={t('settings.appearance.language')}
          >
            <option value="zh">{t('settings.appearance.chinese')}</option>
            <option value="en">{t('settings.appearance.english')}</option>
          </select>
        </div>

        <div className="srow">
          <div className="l">
            <div className="t">{t('settings.appearance.agentLanguage')}</div>
            <div className="d">{t('settings.appearance.agentLanguageDesc')}</div>
          </div>
          <select
            id="agent-language-select"
            value={pinnedLang}
            onChange={handleAgentLanguageChange}
            className="sselect"
            aria-label={t('settings.appearance.agentLanguage')}
          >
            <option value="">
              {t('settings.appearance.agentLanguageFollow', { name: followedName })}
            </option>
            {AGENT_LANGUAGES.map((l) => (
              <option key={l.value} value={l.value}>
                {l.name}
              </option>
            ))}
          </select>
        </div>

        <div className="srow">
          <div className="l">
            <div className="t">{t('osV2.appearance.themeMode')}</div>
            <div className="d">{t('osV2.appearance.themeModeDesc')}</div>
          </div>
          <select
            id="theme-mode-select"
            data-testid="appearance-theme-select"
            value={currentTheme}
            onChange={(e) => setTheme(e.target.value === 'light' ? 'light' : 'dark')}
            className="sselect"
            aria-label={t('osV2.appearance.themeMode')}
          >
            <option value="dark">{t('osV2.appearance.themeDark')}</option>
            <option value="light">{t('osV2.appearance.themeLight')}</option>
          </select>
        </div>

        <div className="srow" style={{ paddingBottom: uiVersion === 'v2' ? undefined : 2 }}>
          <div className="l">
            <div className="t">{t('osV2.appearance.uiVersion')}</div>
            <div className="d">{t('osV2.appearance.uiVersionDesc')}</div>
          </div>
          <select
            id="ui-version-select"
            data-testid="appearance-ui-version-select"
            value={uiVersion}
            onChange={(e) => setUiVersion(e.target.value as UiVersion)}
            className="sselect"
            aria-label={t('osV2.appearance.uiVersion')}
          >
            <option value="v1">{t('osV2.appearance.versionV1')}</option>
            <option value="v2">{t('osV2.appearance.versionV2')}</option>
          </select>
        </div>

        {uiVersion === 'v2' ? (
          <div
            className="srow"
            style={{ flexDirection: 'column', alignItems: 'stretch', paddingBottom: 2 }}
            data-testid="v2-bg-preset-section"
          >
            <div className="l">
              <div className="t">{t('osV2.appearance.v2BgPreset')}</div>
              <div className="d">{t('osV2.appearance.v2BgPresetDesc')}</div>
            </div>
            <div className="v2-bg-grid">
              {V2_BG_PRESETS.map((preset) => (
                <button
                  key={preset.id}
                  type="button"
                  className={`v2-bg-swatch ${v2BgPreset === preset.id ? 'active' : ''}`}
                  data-testid={`v2-bg-preset-${preset.id}`}
                  aria-pressed={v2BgPreset === preset.id}
                  onClick={() => setV2BgPreset(preset.id)}
                >
                  <div className={`v2-bg-preview v2-bg-preview--${preset.id}`} />
                  <div style={{ fontSize: 12, fontWeight: 500, color: 'var(--text-primary)' }}>
                    {t(preset.labelKey)}
                  </div>
                </button>
              ))}
            </div>
          </div>
        ) : null}
      </div>
    </div>
  );
}
