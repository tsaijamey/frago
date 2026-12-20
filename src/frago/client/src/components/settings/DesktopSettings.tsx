/**
 * 全局「设置 → 桌面」一级分区（方案 A）。
 *
 * 以全白话三张卡片承接桌面长期偏好配置，并与后端 ~/.frago/config.json -> desktop
 * 实时持久化及保活中的虚拟桌面页双向同步：
 * 1. 声音与语音（默认声音模式 / 持续聆听 / 语音识别连接状态与跳转）
 * 2. 画面与性能（桌面分辨率 / 画面帧率）
 * 3. 操作员（桌面默认操作员策略，默认跟随全局主操作员）
 */

import { useCallback, useEffect, useMemo, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { AlertTriangle, Monitor, Moon, User, Volume2, VolumeX } from 'lucide-react';
import {
  DESKTOP_SETTINGS_UPDATED_EVENT,
  getDesktopSettings,
  getDesktopVoiceCapabilities,
  updateDesktopSettings,
  type DesktopFps,
  type DesktopNarrationMode,
  type DesktopResolution,
  type DesktopSettings as DesktopSettingsData,
  type DesktopVoiceCapabilities,
} from '@/api/client';
import { agentReasonText, useAgentClients } from '@/hooks/useAgentClients';
import '@/components/desktop/desktop.css';

interface DesktopSettingsProps {
  onOpenGeneralSubTab: (sub: 'harnesses' | 'sidecar') => void;
}

const DEFAULT_SETTINGS: DesktopSettingsData = {
  narration_mode: 'broadcast',
  continuous_listening: false,
  resolution: '1920×1080',
  fps: 30,
  operator_agent: null,
};

const RESOLUTION_OPTIONS: { value: DesktopResolution; zh: string; en: string }[] = [
  { value: '1920×1080', zh: '1920×1080（推荐）', en: '1920×1080 (Recommended)' },
  { value: '1440×900', zh: '1440×900', en: '1440×900' },
  { value: '1280×720', zh: '1280×720', en: '1280×720' },
];

const FPS_OPTIONS: { value: DesktopFps; zh: string; en: string }[] = [
  { value: 30, zh: '30 fps（均衡）', en: '30 fps (Balanced)' },
  { value: 60, zh: '60 fps（流畅）', en: '60 fps (Smooth)' },
  { value: 15, zh: '15 fps（节能）', en: '15 fps (Power saver)' },
];

export default function DesktopSettings({ onOpenGeneralSubTab }: DesktopSettingsProps) {
  const { t, i18n } = useTranslation();
  const isZh = i18n.language?.startsWith('zh');

  const [settings, setSettings] = useState<DesktopSettingsData>(DEFAULT_SETTINGS);
  const [voiceCaps, setVoiceCaps] = useState<DesktopVoiceCapabilities | null>(null);
  const [savingKey, setSavingKey] = useState<string | null>(null);
  const [saveError, setSaveError] = useState<string | null>(null);

  const { agents, mainDefault } = useAgentClients(true);

  const refresh = useCallback(async () => {
    try {
      const data = await getDesktopSettings();
      setSettings(data);
    } catch {
      // 保持默认或当前态
    }
    try {
      const caps = await getDesktopVoiceCapabilities();
      setVoiceCaps(caps);
    } catch {
      setVoiceCaps(null);
    }
  }, []);

  useEffect(() => {
    void refresh();
  }, [refresh]);

  useEffect(() => {
    const onUpdated = (e: Event) => {
      const detail = (e as CustomEvent<DesktopSettingsData>).detail;
      if (detail && typeof detail === 'object') {
        setSettings(detail);
      }
    };
    window.addEventListener(DESKTOP_SETTINGS_UPDATED_EVENT, onUpdated);
    return () => window.removeEventListener(DESKTOP_SETTINGS_UPDATED_EVENT, onUpdated);
  }, []);

  const persistPatch = async (
    key: string,
    patch: Partial<DesktopSettingsData>
  ) => {
    const prev = settings;
    const optimistic = { ...settings, ...patch };
    setSettings(optimistic);
    setSavingKey(key);
    setSaveError(null);
    try {
      const saved = await updateDesktopSettings(patch);
      setSettings(saved);
    } catch {
      setSettings(prev);
      setSaveError(
        t('settings.desktop.saveFailed', '设置没有写入成功，已保持原样。')
      );
    } finally {
      setSavingKey(null);
    }
  };

  const mainDisplayName = useMemo(() => {
    const kernel = mainDefault?.agent_kernel;
    if (!kernel) return t('settings.desktop.operatorUnset', '未设置');
    return agents.find((a) => a.agent_type === kernel)?.display_name ?? kernel;
  }, [agents, mainDefault, t]);

  const operatorUnavailable = useMemo(() => {
    if (settings.operator_agent) {
      const selected = agents.find((a) => a.agent_type === settings.operator_agent);
      return Boolean(selected && !selected.selectable);
    }
    return Boolean(mainDefault?.blocked);
  }, [settings.operator_agent, agents, mainDefault]);

  const voiceStatus = useMemo(() => {
    if (!voiceCaps) {
      return {
        ok: false,
        text: t('settings.desktop.voiceNotConfigured', '尚未配置'),
      };
    }
    if (voiceCaps.tier1_profile_configured) {
      return {
        ok: true,
        text: t('settings.desktop.voiceReady', '已就绪 · 实时识别可用'),
      };
    }
    if (voiceCaps.local_stt?.available || voiceCaps.browser_speech_fallback) {
      return {
        ok: true,
        text: t('settings.desktop.voiceLocalReady', '已就绪 · 实时识别可用'),
      };
    }
    return {
      ok: false,
      text: t('settings.desktop.voiceNotConfigured', '尚未配置'),
    };
  }, [voiceCaps, t]);

  const curOperatorValue = settings.operator_agent || 'follow';

  return (
    <div className="dt-set-stack">
      {saveError ? (
        <div className="dt-set-note-warn" role="alert" data-testid="settings-desktop-error">
          <span className="msg">
            <AlertTriangle size={14} />
            <span>{saveError}</span>
          </span>
        </div>
      ) : null}

      {/* 卡片 1：声音与语音 */}
      <div className="s-card dt-set-card" data-testid="settings-desktop-audio">
        <div className="ssec">
          <div className="ssec-h">
            <h3>
              <Volume2 size={14} />
              <span>{t('settings.desktop.audioCardTitle', '声音与语音')}</span>
            </h3>
          </div>

          <div className="srow">
            <div className="l">
              <div className="t">{t('settings.desktop.defaultSoundMode', '默认声音模式')}</div>
              <div className="d">
                {t(
                  'settings.desktop.defaultSoundModeDesc',
                  '打开桌面时默认的声音与字幕方式，随时可在桌面顶栏切换。'
                )}
              </div>
            </div>
            <div
              className="mode-seg-group"
              role="radiogroup"
              aria-label={t('settings.desktop.defaultSoundMode', '默认声音模式')}
              data-testid="settings-desktop-narration"
            >
              {(
                [
                  {
                    mode: 'broadcast' as DesktopNarrationMode,
                    Icon: Volume2,
                    label: t('desktop.soundModeBroadcast', '声音 + 字幕'),
                  },
                  {
                    mode: 'mute_audio' as DesktopNarrationMode,
                    Icon: VolumeX,
                    label: t('desktop.soundModeMute', '只看字幕'),
                  },
                  {
                    mode: 'silent' as DesktopNarrationMode,
                    Icon: Moon,
                    label: t('desktop.soundModeSilent', '安静模式'),
                  },
                ]
              ).map(({ mode, Icon, label }) => (
                <button
                  key={mode}
                  type="button"
                  className={`mode-seg-pill ${settings.narration_mode === mode ? 'is-active' : ''}`}
                  role="radio"
                  aria-checked={settings.narration_mode === mode}
                  data-mode={mode}
                  disabled={savingKey === 'narration_mode'}
                  onClick={() => void persistPatch('narration_mode', { narration_mode: mode })}
                >
                  <Icon size={12} />
                  <span>{label}</span>
                </button>
              ))}
            </div>
          </div>

          <div className="srow">
            <div className="l">
              <div className="t">{t('settings.desktop.continuousListening', '持续聆听')}</div>
              <div className="d">
                {t(
                  'settings.desktop.continuousListeningDesc',
                  '开启后不用每次点右下角花瓣图标，随时开口就能接着说；安静一会儿自动暂停。'
                )}
              </div>
            </div>
            <button
              type="button"
              className="dt-set-switch-btn"
              role="switch"
              aria-checked={settings.continuous_listening}
              aria-label={t('settings.desktop.continuousListening', '持续聆听')}
              data-testid="settings-desktop-continuous"
              disabled={savingKey === 'continuous_listening'}
              onClick={() =>
                void persistPatch('continuous_listening', {
                  continuous_listening: !settings.continuous_listening,
                })
              }
            >
              <span
                className={`dv-switch ${settings.continuous_listening ? 'is-on' : ''}`}
                aria-hidden="true"
              />
            </button>
          </div>

          <div className="srow">
            <div className="l">
              <div className="t">{t('settings.desktop.voiceConnection', '语音识别连接')}</div>
              <div className="d">
                {t(
                  'settings.desktop.voiceConnectionDesc',
                  '用于把你对着桌面说的话实时转成文字，连接参数在「常规」中统一维护。'
                )}
              </div>
            </div>
            <div className="dt-set-right">
              <span
                className={`dt-set-status ${voiceStatus.ok ? 'ok' : 'warn'}`}
                data-testid="settings-desktop-voice-status"
              >
                <i />
                {voiceStatus.text}
              </span>
              <a
                href="#/settings?tab=general&sub=sidecar"
                className="dt-set-link"
                data-testid="settings-desktop-voice-link"
                onClick={(e) => {
                  e.preventDefault();
                  onOpenGeneralSubTab('sidecar');
                }}
              >
                {t('settings.desktop.gotoGeneralModify', '前往「常规」修改 →')}
              </a>
            </div>
          </div>
        </div>
      </div>

      {/* 卡片 2：画面与性能 */}
      <div className="s-card dt-set-card" data-testid="settings-desktop-display">
        <div className="ssec">
          <div className="ssec-h">
            <h3>
              <Monitor size={14} />
              <span>{t('settings.desktop.displayCardTitle', '画面与性能')}</span>
            </h3>
          </div>

          <div className="srow">
            <div className="l">
              <div className="t">{t('settings.desktop.resolution', '桌面分辨率')}</div>
              <div className="d">
                {t(
                  'settings.desktop.resolutionDesc',
                  '设置虚拟桌面的画布清晰度与视野宽度，画面会自动适配你的浏览器窗口。'
                )}
              </div>
            </div>
            <select
              className="sselect dt-set-select"
              aria-label={t('settings.desktop.resolution', '桌面分辨率')}
              data-testid="settings-desktop-res"
              value={settings.resolution}
              disabled={savingKey === 'resolution'}
              onChange={(e) =>
                void persistPatch('resolution', {
                  resolution: e.target.value as DesktopResolution,
                })
              }
            >
              {RESOLUTION_OPTIONS.map((opt) => (
                <option key={opt.value} value={opt.value}>
                  {isZh ? opt.zh : opt.en}
                </option>
              ))}
            </select>
          </div>

          <div className="srow">
            <div className="l">
              <div className="t">{t('settings.desktop.fps', '画面帧率')}</div>
              <div className="d">
                {t(
                  'settings.desktop.fpsDesc',
                  '控制虚拟桌面画面的刷新流畅度，日常推荐 30 fps，高动态场景可调至 60 fps。'
                )}
              </div>
            </div>
            <select
              className="sselect dt-set-select"
              aria-label={t('settings.desktop.fps', '画面帧率')}
              data-testid="settings-desktop-fps"
              value={String(settings.fps)}
              disabled={savingKey === 'fps'}
              onChange={(e) =>
                void persistPatch('fps', {
                  fps: Number(e.target.value) as DesktopFps,
                })
              }
            >
              {FPS_OPTIONS.map((opt) => (
                <option key={opt.value} value={String(opt.value)}>
                  {isZh ? opt.zh : opt.en}
                </option>
              ))}
            </select>
          </div>
        </div>
      </div>

      {/* 卡片 3：操作员 */}
      <div className="s-card dt-set-card" data-testid="settings-desktop-operator">
        <div className="ssec">
          <div className="ssec-h">
            <h3>
              <User size={14} />
              <span>{t('settings.desktop.operatorCardTitle', '操作员')}</span>
            </h3>
          </div>

          <div className="srow">
            <div className="l">
              <div className="t">{t('settings.desktop.defaultOperator', '桌面默认操作员')}</div>
              <div className="d">
                {t(
                  'settings.desktop.defaultOperatorDesc',
                  '负责在虚拟桌面里帮你操作应用与浏览器的助手，默认跟随全局主操作员。'
                )}
              </div>
            </div>
            <select
              className="sselect dt-set-select"
              aria-label={t('settings.desktop.defaultOperator', '桌面默认操作员')}
              data-testid="settings-desktop-operator-select"
              value={curOperatorValue}
              disabled={savingKey === 'operator_agent'}
              onChange={(e) => {
                const next = e.target.value === 'follow' ? null : e.target.value;
                void persistPatch('operator_agent', { operator_agent: next });
              }}
            >
              <option value="follow">
                {t('settings.desktop.followMainOperator', {
                  name: mainDisplayName,
                  defaultValue: '跟随全局主操作员（当前 {{name}}）',
                })}
              </option>
              {agents.map((a) => {
                const reason = !a.selectable && a.reason ? agentReasonText(a.reason) : null;
                const isSelected = a.agent_type === settings.operator_agent;
                return (
                  <option
                    key={a.agent_type}
                    value={a.agent_type}
                    disabled={!a.selectable && !isSelected}
                    title={reason ?? undefined}
                  >
                    {a.display_name}
                    {reason ? ` — ${reason}` : ''}
                  </option>
                );
              })}
            </select>
          </div>

          {operatorUnavailable ? (
            <div className="dt-set-note-warn" data-testid="settings-desktop-operator-warn">
              <span className="msg">
                <AlertTriangle size={14} />
                <span>
                  {t(
                    'settings.desktop.operatorUnavailableWarn',
                    '当前跟随的全局主操作员暂不可用，请前往「常规」检查或在此指定其他操作员。'
                  )}
                </span>
              </span>
              <a
                href="#/settings?tab=general&sub=harnesses"
                className="dt-set-link"
                onClick={(e) => {
                  e.preventDefault();
                  onOpenGeneralSubTab('harnesses');
                }}
              >
                {t('settings.desktop.gotoGeneral', '前往「常规」→')}
              </a>
            </div>
          ) : null}
        </div>
      </div>
    </div>
  );
}
