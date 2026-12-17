/**
 * 虚拟桌面常驻页（方案 A · 极简单行页头）。
 *
 * 切去别的页面时，`PageHost` 把这一页保留在 DOM 中且不卸载 iframe，WebSocket 与画布
 * 帧流不断连。
 *
 * 顶部单行 52px 页头仅保留干净标题与右侧 4 处高频控件：
 * 1. 连接状态灯；
 * 2. 声音三态切换（「声音 + 字幕」「只看字幕」「安静模式」）；
 * 3. 重新载入图标；
 * 4. 设置齿轮图标（直达全局「设置 → 桌面」）。
 * 长期配置（分辨率、帧率、持续聆听、默认操作员）统一归口全局「设置 → 桌面」。
 */

import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Monitor, Moon, RefreshCw, Settings, Square, Volume2, VolumeX } from 'lucide-react';
import {
  DESKTOP_SETTINGS_UPDATED_EVENT,
  desktopAppUrl,
  emitDesktopSettingsUpdated,
  getActiveDesktopSession,
  getDesktopNarrationMode,
  getDesktopSettings,
  interruptDesktopExecution,
  setDesktopNarrationMode,
  type DesktopFps,
  type DesktopNarrationMode,
  type DesktopResolution,
  type DesktopSettings,
} from '@/api/client';
import {
  agentReasonText,
  pickDefaultAgent,
  useAgentClients,
} from '@/hooks/useAgentClients';
import { usePageStore } from '@/stores/pageStore';
import { useWebSocket } from '@/hooks/useWebSocket';
import EmptyState from '@/components/ui/EmptyState';
import VirtualPointerOverlay, {
  type SpotlightRectState,
  type VirtualCursorState,
} from '@/components/shared/VirtualPointerOverlay';
import './desktop.css';

type FrameState = 'loading' | 'ready' | 'error';

const VALID_NARRATION_MODES = new Set<DesktopNarrationMode>(['broadcast', 'mute_audio', 'silent']);

function parseNarrationMode(raw: unknown): DesktopNarrationMode | null {
  if (typeof raw === 'string' && VALID_NARRATION_MODES.has(raw as DesktopNarrationMode)) {
    return raw as DesktopNarrationMode;
  }
  return null;
}

const DEFAULT_DESKTOP_SETTINGS: DesktopSettings = {
  narration_mode: 'broadcast',
  continuous_listening: false,
  resolution: '1920×1080',
  fps: 30,
  operator_agent: null,
};

export default function DesktopPage() {
  const { t } = useTranslation();
  const sessionId = usePageStore((s) => s.desktopSessionId);
  const explicitSessionId = usePageStore((s) => s.desktopExplicitSessionId);
  const setDesktopSessionId = usePageStore((s) => s.setDesktopSessionId);
  const pendingDesktopUrl = usePageStore((s) => s.pendingDesktopUrl);
  const consumePendingDesktopUrl = usePageStore((s) => s.consumePendingDesktopUrl);
  const currentPage = usePageStore((s) => s.currentPage);
  const isActive = currentPage === 'desktop';
  const [sharedCursor, setSharedCursor] = useState<VirtualCursorState>({ visible: false, x: 0, y: 0 });
  const [sharedSpotlight, setSharedSpotlight] = useState<SpotlightRectState | null>(null);
  const iframeRef = useRef<HTMLIFrameElement | null>(null);
  const userPickedNarrationRef = useRef(false);
  const narrationReqSeqRef = useRef(0);
  const voiceCaptionClearTimerRef = useRef<number | null>(null);
  const voiceNoticeClearTimerRef = useRef<number | null>(null);
  const lastEscPressRef = useRef<number>(0);

  const [frameState, setFrameState] = useState<FrameState>('loading');
  const [reloadKey, setReloadKey] = useState(0);
  const [settings, setSettings] = useState<DesktopSettings>(DEFAULT_DESKTOP_SETTINGS);

  const [voiceListenMode, setVoiceListenMode] = useState<'idle' | 'ptt' | 'continuous'>('idle');
  const [voiceSpeaking, setVoiceSpeaking] = useState<boolean>(false);
  const [voiceTranscribing, setVoiceTranscribing] = useState<boolean>(false);
  const [voiceExecuting, setVoiceExecuting] = useState<boolean>(false);
  const [voiceTranscript, setVoiceTranscript] = useState<string>('');
  const [voiceTranscriptFinal, setVoiceTranscriptFinal] = useState<boolean>(true);
  const [voiceNotice, setVoiceNotice] = useState<string>('');

  const settingsRef = useRef<DesktopSettings>(DEFAULT_DESKTOP_SETTINGS);

  const {
    agents: rawAgents,
    fallbackDefault,
    mainDefault,
  } = useAgentClients(true);

  // 有效桌面操作员：若在「设置 → 桌面」指定了特定操作员则用之，否则跟随全局默认主操作员。
  const effectiveOperatorAgent = useMemo(() => {
    if (settings.operator_agent) return settings.operator_agent;
    const mainKernel = mainDefault?.agent_kernel;
    if (mainKernel && rawAgents.some((a) => a.agent_type === mainKernel)) {
      return mainKernel;
    }
    return pickDefaultAgent(rawAgents, fallbackDefault, mainDefault) ?? '';
  }, [settings.operator_agent, mainDefault, rawAgents, fallbackDefault]);

  const operatorStatus = useMemo(() => {
    if (settings.operator_agent) {
      const target = rawAgents.find((a) => a.agent_type === settings.operator_agent);
      if (target && !target.selectable) {
        return {
          unavailable: true,
          name: target.display_name || target.agent_type,
          reason: target.reason ? (agentReasonText(target.reason) ?? target.reason) : undefined,
        };
      }
      return { unavailable: false, name: target?.display_name ?? settings.operator_agent, reason: undefined };
    }
    if (mainDefault?.blocked) {
      const target = rawAgents.find((a) => a.agent_type === mainDefault.agent_kernel);
      return {
        unavailable: true,
        name: target?.display_name ?? mainDefault.agent_kernel ?? '',
        reason: mainDefault.block_reason
          ? (agentReasonText(mainDefault.block_reason) ?? mainDefault.block_reason)
          : undefined,
      };
    }
    return { unavailable: false, name: '', reason: undefined };
  }, [settings.operator_agent, rawAgents, mainDefault]);

  const src = desktopAppUrl(explicitSessionId);
  const { isConnected } = useWebSocket({ autoConnect: true });

  const postToStage = useCallback((payload: Record<string, unknown>) => {
    try {
      iframeRef.current?.contentWindow?.postMessage(payload, '*');
    } catch {
      // ignore transient errors before iframe document is ready
    }
  }, []);

  const syncStageWithSettings = useCallback(
    (next: DesktopSettings, operator?: string) => {
      postToStage({
        type: 'frago:desktop-config',
        resolution: next.resolution,
        fps: `${next.fps} fps`,
        narrationMode: next.narration_mode,
        narrator: next.narration_mode === 'broadcast',
        continuousListening: next.continuous_listening,
      });
      const targetAgent = next.operator_agent || operator || '';
      if (targetAgent) {
        postToStage({ type: 'frago:desktop-agent', agent: targetAgent });
      }
    },
    [postToStage]
  );

  // 从服务端持久化配置加载（含回退兼容旧 /narration-mode 接口）
  const loadDesktopSettings = useCallback(
    async (opts?: { respectUserNarration?: boolean }) => {
      try {
        const res = await getDesktopSettings();
        const prev = settingsRef.current;
        const resolvedNarration =
          opts?.respectUserNarration && userPickedNarrationRef.current
            ? prev.narration_mode
            : (parseNarrationMode(res?.narration_mode) ?? prev.narration_mode);
        const merged: DesktopSettings = {
          narration_mode: resolvedNarration,
          continuous_listening: Boolean(res?.continuous_listening),
          resolution: (res?.resolution as DesktopResolution) || prev.resolution,
          fps: (res?.fps as DesktopFps) || prev.fps,
          operator_agent: res?.operator_agent ?? null,
        };
        settingsRef.current = merged;
        setSettings(merged);
        syncStageWithSettings(merged, effectiveOperatorAgent);
        return;
      } catch {
        // 兼容仅存在旧 narration-mode 端点的测试或降级场景
      }

      try {
        const res = await getDesktopNarrationMode();
        if (opts?.respectUserNarration && userPickedNarrationRef.current) return;
        const nextMode = parseNarrationMode(res?.narration_mode);
        if (!nextMode) return;
        const merged: DesktopSettings = {
          ...settingsRef.current,
          narration_mode: nextMode,
        };
        settingsRef.current = merged;
        setSettings(merged);
        syncStageWithSettings(merged, effectiveOperatorAgent);
      } catch {
        // 挂载期瞬时错误保持默认，不阻塞舞台
      }
    },
    [effectiveOperatorAgent, syncStageWithSettings]
  );

  const prevIsActiveRef = useRef<boolean>(isActive);

  useEffect(() => {
    void loadDesktopSettings({ respectUserNarration: true });
  }, [loadDesktopSettings]);

  // 切回桌面页时同步最新持久化设置（首次挂载已拉取一次，避免重复请求）
  useEffect(() => {
    postToStage({ type: 'frago:desktop-visibility', visible: isActive });
    const wasActive = prevIsActiveRef.current;
    prevIsActiveRef.current = isActive;
    if (!wasActive && isActive) {
      void loadDesktopSettings({ respectUserNarration: false });
    }
  }, [isActive, postToStage, loadDesktopSettings]);

  // 监听全局「设置 → 桌面」修改广播，实时同步保活中的舞台
  useEffect(() => {
    const onSettingsUpdated = (e: Event) => {
      const detail = (e as CustomEvent<DesktopSettings>).detail;
      if (!detail || typeof detail !== 'object') return;
      const merged: DesktopSettings = {
        narration_mode: parseNarrationMode(detail.narration_mode) ?? settingsRef.current.narration_mode,
        continuous_listening: Boolean(detail.continuous_listening),
        resolution: detail.resolution || settingsRef.current.resolution,
        fps: detail.fps || settingsRef.current.fps,
        operator_agent: detail.operator_agent ?? null,
      };
      settingsRef.current = merged;
      setSettings(merged);
      syncStageWithSettings(merged, effectiveOperatorAgent);
    };
    window.addEventListener(DESKTOP_SETTINGS_UPDATED_EVENT, onSettingsUpdated);
    return () => window.removeEventListener(DESKTOP_SETTINGS_UPDATED_EVENT, onSettingsUpdated);
  }, [effectiveOperatorAgent, syncStageWithSettings]);

  // 有效操作员就绪后同步给画布
  useEffect(() => {
    if (!effectiveOperatorAgent || frameState !== 'ready') return;
    postToStage({ type: 'frago:desktop-agent', agent: effectiveOperatorAgent });
  }, [effectiveOperatorAgent, frameState, postToStage]);

  // 双向同步：接收画布内会话变更、声音模式变更与语音字幕状态
  useEffect(() => {
    const onMessage = (e: MessageEvent) => {
      const data = e.data;
      if (!data || typeof data !== 'object') return;
      if (data.type === 'frago:desktop-session') {
        const nextSid = typeof data.sessionId === 'string' && data.sessionId.trim() ? data.sessionId.trim() : null;
        setDesktopSessionId(nextSid, { clearExplicit: !!data.reset });
        return;
      }
      if (data.type === 'frago:desktop-state') {
        const incomingMode =
          parseNarrationMode(data.narrationMode) ??
          (typeof data.narrator === 'boolean' ? (data.narrator ? 'broadcast' : 'mute_audio') : null);
        if (incomingMode && incomingMode !== settingsRef.current.narration_mode) {
          userPickedNarrationRef.current = true;
          const nextSettings: DesktopSettings = {
            ...settingsRef.current,
            narration_mode: incomingMode,
          };
          settingsRef.current = nextSettings;
          setSettings(nextSettings);
          const reqSeq = ++narrationReqSeqRef.current;
          setDesktopNarrationMode(incomingMode)
            .then((res) => {
              if (reqSeq !== narrationReqSeqRef.current) return;
              const saved = parseNarrationMode(res?.narration_mode);
              if (saved) {
                const synced: DesktopSettings = { ...settingsRef.current, narration_mode: saved };
                settingsRef.current = synced;
                setSettings(synced);
                emitDesktopSettingsUpdated(synced);
              }
            })
            .catch(() => {
              // 保留前端态，由后续交互或刷新再同步
            });
        }
        if (data.voiceListenMode === 'idle' || data.voiceListenMode === 'ptt' || data.voiceListenMode === 'continuous') {
          setVoiceListenMode(data.voiceListenMode);
        }
        if (typeof data.voiceSpeaking === 'boolean') {
          setVoiceSpeaking(data.voiceSpeaking);
        }
        if (typeof data.voiceTranscribing === 'boolean') {
          setVoiceTranscribing(data.voiceTranscribing);
        }
        if (typeof data.voiceExecuting === 'boolean') {
          setVoiceExecuting(data.voiceExecuting);
        }
        if (typeof data.voiceTranscript === 'string' && data.voiceTranscript.trim()) {
          setVoiceTranscript(data.voiceTranscript.trim());
          setVoiceTranscriptFinal(data.voiceFinal !== false);
          if (voiceCaptionClearTimerRef.current !== null) {
            window.clearTimeout(voiceCaptionClearTimerRef.current);
          }
          if (data.voiceFinal !== false) {
            voiceCaptionClearTimerRef.current = window.setTimeout(() => {
              setVoiceTranscript('');
            }, 4600);
          }
        }
        if (typeof data.voiceNotice === 'string' && data.voiceNotice.trim()) {
          const nextNotice = data.voiceNotice.trim();
          setVoiceNotice(nextNotice);
          if (voiceNoticeClearTimerRef.current !== null) {
            window.clearTimeout(voiceNoticeClearTimerRef.current);
          }
          voiceNoticeClearTimerRef.current = window.setTimeout(() => {
            setVoiceNotice((cur) => (cur === nextNotice ? '' : cur));
          }, 2600);
        }
      }
    };
    window.addEventListener('message', onMessage);
    return () => window.removeEventListener('message', onMessage);
  }, [setDesktopSessionId]);

  useEffect(() => {
    if (explicitSessionId || sessionId) return;
    let cancelled = false;
    getActiveDesktopSession()
      .then((res) => {
        if (cancelled) return;
        if (res?.restored && res.session_id) {
          const cur = usePageStore.getState().desktopSessionId;
          if (!cur) setDesktopSessionId(res.session_id);
        }
      })
      .catch(() => {
        // 忽略挂载期的瞬时网络错误，由 iframe 内同步兜底
      });
    return () => {
      cancelled = true;
    };
  }, [explicitSessionId, sessionId, setDesktopSessionId]);

  // 承接从会话配方浮层「转入完整虚拟桌面」平滑交接过来的配方地址
  useEffect(() => {
    if (!isActive || frameState !== 'ready' || !pendingDesktopUrl) return;
    const url = consumePendingDesktopUrl();
    if (!url) return;
    postToStage({ type: 'frago:desktop-open-url', url });
  }, [isActive, frameState, pendingDesktopUrl, consumePendingDesktopUrl, postToStage]);

  // 允许虚拟桌面舞台按需驱动宿主级共享光标/聚光灯标注（与配方浮层共用 VirtualPointerOverlay）
  useEffect(() => {
    const onSharedPointer = (e: MessageEvent) => {
      const data = e.data;
      if (!data || typeof data !== 'object') return;
      if (data.type === 'frago:shared-pointer') {
        if (data.cursor) setSharedCursor(data.cursor as VirtualCursorState);
        if ('spotlight' in data) setSharedSpotlight((data.spotlight as SpotlightRectState | null) ?? null);
      }
    };
    window.addEventListener('message', onSharedPointer);
    return () => window.removeEventListener('message', onSharedPointer);
  }, []);

  useEffect(() => {
    return () => {
      if (voiceCaptionClearTimerRef.current !== null) window.clearTimeout(voiceCaptionClearTimerRef.current);
      if (voiceNoticeClearTimerRef.current !== null) window.clearTimeout(voiceNoticeClearTimerRef.current);
    };
  }, []);

  // 桌面快捷键转发（右 Alt 对讲 / 双击右 Ctrl 或 Alt+Space 持续聆听 / 双击 Esc 急停）
  useEffect(() => {
    if (!isActive) return;

    const postHotkey = (action: 'alt-right-down' | 'alt-right-up' | 'ctrl-right-down' | 'esc-double') => {
      postToStage({ type: 'frago:desktop-hotkey', action });
    };

    const isEditableElement = (el: EventTarget | null): boolean => {
      if (!(el instanceof HTMLElement)) return false;
      const tag = el.tagName;
      return tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || el.isContentEditable;
    };

    const onKeyDown = (e: KeyboardEvent) => {
      if (e.code === 'AltRight') {
        e.preventDefault();
        if (!e.repeat) postHotkey('alt-right-down');
      } else if (e.code === 'ControlRight' && !e.repeat) {
        postHotkey('ctrl-right-down');
      } else if (e.altKey && e.code === 'Space' && !e.repeat && !isEditableElement(e.target)) {
        e.preventDefault();
        postToStage({ type: 'frago:desktop-voice-cmd', action: 'toggle-continuous' });
      } else if (e.code === 'Escape' && !e.repeat && !isEditableElement(e.target)) {
        const now = Date.now();
        if (now - lastEscPressRef.current <= 600) {
          lastEscPressRef.current = 0;
          postHotkey('esc-double');
        } else {
          lastEscPressRef.current = now;
        }
      }
    };

    const onKeyUp = (e: KeyboardEvent) => {
      if (e.code === 'AltRight') {
        e.preventDefault();
        postHotkey('alt-right-up');
      }
    };

    window.addEventListener('keydown', onKeyDown, true);
    window.addEventListener('keyup', onKeyUp, true);
    return () => {
      window.removeEventListener('keydown', onKeyDown, true);
      window.removeEventListener('keyup', onKeyUp, true);
    };
  }, [isActive, postToStage]);

  useEffect(() => {
    if (frameState !== 'loading') return;
    const timer = window.setTimeout(() => {
      setFrameState((prev) => (prev === 'loading' ? 'error' : prev));
    }, 20_000);
    return () => window.clearTimeout(timer);
  }, [frameState, reloadKey]);

  const reload = () => {
    setFrameState('loading');
    setReloadKey((prev) => prev + 1);
  };

  const selectNarrationMode = (next: DesktopNarrationMode) => {
    userPickedNarrationRef.current = true;
    const nextSettings: DesktopSettings = {
      ...settingsRef.current,
      narration_mode: next,
    };
    settingsRef.current = nextSettings;
    setSettings(nextSettings);
    postToStage({
      type: 'frago:desktop-config',
      resolution: nextSettings.resolution,
      fps: `${nextSettings.fps} fps`,
      narrationMode: next,
      narrator: next === 'broadcast',
      continuousListening: nextSettings.continuous_listening,
    });
    const reqSeq = ++narrationReqSeqRef.current;
    setDesktopNarrationMode(next)
      .then((res) => {
        if (reqSeq !== narrationReqSeqRef.current) return;
        const saved = parseNarrationMode(res?.narration_mode);
        if (saved) {
          const synced: DesktopSettings = { ...settingsRef.current, narration_mode: saved };
          settingsRef.current = synced;
          setSettings(synced);
          emitDesktopSettingsUpdated(synced);
          if (saved !== next) {
            postToStage({
              type: 'frago:desktop-config',
              resolution: synced.resolution,
              fps: `${synced.fps} fps`,
              narrationMode: saved,
              narrator: saved === 'broadcast',
              continuousListening: synced.continuous_listening,
            });
          }
        }
      })
      .catch(() => {
        // 保持当前选中态，不强行回弹
      });
  };

  const handleVoiceStop = () => {
    if (voiceListenMode !== 'idle') {
      setVoiceListenMode('idle');
      postToStage({ type: 'frago:desktop-voice-cmd', action: 'stop-listening' });
    }
    setVoiceSpeaking(false);
    setVoiceExecuting(false);
    postToStage({ type: 'frago:desktop-voice-cmd', action: 'emergency-stop' });
    if (frameState !== 'ready') {
      interruptDesktopExecution({ session_id: sessionId, reason: 'toolbar_emergency_stop' }).catch(() => {});
    }
  };

  const isVoiceBusy =
    voiceListenMode !== 'idle' || voiceTranscribing || voiceSpeaking || voiceExecuting;
  const showVoiceFloat = isVoiceBusy || Boolean(voiceTranscript) || Boolean(voiceNotice);
  const voiceCaptionText =
    voiceTranscript ||
    voiceNotice ||
    (voiceListenMode === 'ptt'
      ? t('desktop.voiceSpeaking', '说话中…')
      : voiceListenMode === 'continuous'
        ? t('desktop.voiceListening', '聆听中，请直接说话')
        : voiceTranscribing
          ? t('desktop.voiceTranscribing', '识别中…')
          : voiceSpeaking
            ? t('desktop.voicePlaying', '播报中…')
            : t('desktop.voiceActing', '正在执行…'));

  const status = !isConnected
    ? { pillClass: 'warn', label: t('desktop.statusDisconnected', '未连接') }
    : frameState === 'loading'
      ? { pillClass: '', label: t('desktop.statusLoading', '加载中') }
      : frameState === 'error'
        ? { pillClass: 'warn', label: t('desktop.statusError', '加载失败') }
        : { pillClass: 'ok', label: t('desktop.statusConnected', '已连接') };

  const showCanvas = isConnected && frameState === 'ready';
  const narrationMode = settings.narration_mode;

  return (
    <div className="dt-page">
      <header className="ui-page-header ph" data-testid="desktop-header">
        <div className="ui-page-header-titles">
          <h1 className="ui-page-header-title">{t('sidebar.nav.desktop')}</h1>
        </div>
        <div className="ui-page-header-actions dt-head-acts">
          {operatorStatus.unavailable ? (
            <span className="dt-operator-alert" data-testid="desktop-agent-stale" title={operatorStatus.reason}>
              <span>
                {t('desktop.agentStale', {
                  name: operatorStatus.name,
                  defaultValue: '默认操作员不可用',
                })}
              </span>
              <a
                data-testid="desktop-agent-goto-settings"
                href="#/settings?tab=desktop"
                className="dt-operator-alert-link"
              >
                {t('desktop.agentGotoSettings', { defaultValue: '前往设置' })}
              </a>
            </span>
          ) : null}

          <span
            className={`dt-pill ${status.pillClass} dt-status inline-flex h-[24px] items-center gap-1.5 rounded-full border px-[9px] text-[12px] ${
              status.pillClass === 'ok'
                ? 'border-border-color bg-bg-primary text-text-secondary'
                : status.pillClass === 'warn'
                  ? 'border-accent-warning-border bg-accent-warning-10 text-accent-warning'
                  : 'border-border-color bg-bg-primary text-text-secondary'
            }`}
            data-testid="desktop-status-pill"
          >
            <span
              className={`dot inline-block h-[6px] w-[6px] rounded-full ${
                status.pillClass === 'ok'
                  ? 'bg-accent-primary'
                  : status.pillClass === 'warn'
                    ? 'bg-accent-warning'
                    : 'bg-text-muted'
              }`}
            />
            {status.label}
          </span>

          <div
            className="mode-seg-group"
            role="radiogroup"
            aria-label={t('desktop.soundModeLabel', '声音模式')}
            data-testid="desktop-narration-mode"
          >
            <button
              type="button"
              className={`mode-seg-pill ${narrationMode === 'broadcast' ? 'is-active' : ''}`}
              role="radio"
              aria-checked={narrationMode === 'broadcast'}
              data-mode="broadcast"
              onClick={() => selectNarrationMode('broadcast')}
              title={t('desktop.soundModeBroadcastHint', '声音 + 字幕：边看画面边听实时语音和字幕')}
            >
              <Volume2 size={12} />
              <span>{t('desktop.soundModeBroadcast', '声音 + 字幕')}</span>
            </button>
            <button
              type="button"
              className={`mode-seg-pill ${narrationMode === 'mute_audio' ? 'is-active' : ''}`}
              role="radio"
              aria-checked={narrationMode === 'mute_audio'}
              data-mode="mute_audio"
              onClick={() => selectNarrationMode('mute_audio')}
              title={t('desktop.soundModeMuteHint', '只看字幕：关闭声音，只保留画面字幕')}
            >
              <VolumeX size={12} />
              <span>{t('desktop.soundModeMute', '只看字幕')}</span>
            </button>
            <button
              type="button"
              className={`mode-seg-pill ${narrationMode === 'silent' ? 'is-active' : ''}`}
              role="radio"
              aria-checked={narrationMode === 'silent'}
              data-mode="silent"
              onClick={() => selectNarrationMode('silent')}
              title={t('desktop.soundModeSilentHint', '安静模式：声音和字幕都关闭')}
            >
              <Moon size={12} />
              <span>{t('desktop.soundModeSilent', '安静模式')}</span>
            </button>
          </div>

          <button
            type="button"
            className="ui-icon-btn dt-head-icon-btn"
            data-testid="desktop-reload-btn"
            onClick={reload}
            title={t('desktop.reload', '重新载入桌面')}
            aria-label={t('desktop.reload', '重新载入桌面')}
          >
            <RefreshCw size={15} strokeWidth={1.75} />
          </button>

          <a
            href="#/settings?tab=desktop"
            className="ui-icon-btn dt-head-icon-btn"
            data-testid="desktop-settings-btn"
            title={t('desktop.openSettings', '桌面设置')}
            aria-label={t('desktop.openSettingsAria', '前往桌面设置')}
          >
            <Settings size={15} strokeWidth={1.75} />
          </a>
        </div>
      </header>

      <div className="aos-workspace-split">
        <div className="dt-stage">
          <iframe
            key={reloadKey}
            ref={iframeRef}
            className="desktop-page-frame dt-frame"
            style={{ visibility: showCanvas ? 'visible' : 'hidden' }}
            src={src}
            title={t('sidebar.nav.desktop')}
            allow="microphone; autoplay"
            onLoad={() => {
              setFrameState('ready');
              postToStage({
                type: 'frago:desktop-visibility',
                visible: usePageStore.getState().currentPage === 'desktop',
              });
              syncStageWithSettings(settingsRef.current, effectiveOperatorAgent);
            }}
            onError={() => setFrameState('error')}
          />

          {showVoiceFloat ? (
            <div
              className={`dt-voice-float ${voiceTranscript && !voiceTranscriptFinal ? 'is-interim' : ''}`}
              data-testid="desktop-voice-float"
              role="status"
              aria-live="polite"
            >
              <span
                className={`dt-voice-float-dot ${voiceListenMode !== 'idle' ? 'is-pulsing' : ''}`}
                aria-hidden="true"
              />
              <span
                className="dt-voice-float-text"
                data-testid="desktop-voice-caption-bubble"
              >
                {voiceCaptionText}
              </span>
              {isVoiceBusy ? (
                <button
                  type="button"
                  className="dt-voice-float-stop"
                  data-testid="desktop-voice-stop"
                  onClick={handleVoiceStop}
                  title={t('desktop.voiceStopHint', '停止当前操作并静音（双击 Esc）')}
                >
                  <Square size={9} fill="currentColor" />
                  <span>{t('desktop.voiceStop', '停止')}</span>
                </button>
              ) : null}
            </div>
          ) : null}

          {!showCanvas && (
            <div className="dt-placeholder">
              <EmptyState
                Icon={Monitor}
                title={
                  !isConnected
                    ? t('desktop.offlineTitle', '桌面未连接')
                    : frameState === 'error'
                      ? t('desktop.errorTitle', '桌面加载失败')
                      : t('desktop.loadingTitle', '正在启动桌面…')
                }
                description={
                  !isConnected
                    ? t(
                        'desktop.offlineDesc',
                        '正在等待本地服务连接，服务恢复后将自动重连。'
                      )
                    : frameState === 'error'
                      ? t('desktop.errorDesc', '请尝试重新载入；若持续失败，请检查本地服务是否正在运行。')
                      : t('desktop.loadingDesc', '就绪后画布将在此处显示。')
                }
                action={
                  frameState === 'error' || !isConnected ? (
                    <button type="button" className="page-header-btn" onClick={reload}>
                      <RefreshCw size={14} strokeWidth={1.75} />
                      {t('desktop.reload', '重新载入桌面')}
                    </button>
                  ) : undefined
                }
              />
            </div>
          )}
          <VirtualPointerOverlay
            cursor={sharedCursor}
            spotlight={sharedSpotlight}
            testIdPrefix="desktop-vp"
          />
        </div>
      </div>
    </div>
  );
}
