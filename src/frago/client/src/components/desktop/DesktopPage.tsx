/**
 * 虚拟桌面（agent_os）常驻页。
 *
 * 切去别的页面时，`PageHost` 把这一页保留在 DOM 中且不卸载 iframe，WebSocket 与画布
 * 帧流不断连。
 *
 * 将连接状态、分辨率、FPS、旁路女声守护开关、Observe/Takeover 模式切换、刷新/解锁
 * 与虚拟应用切换统一归拢至顶部页头与单行紧凑工具条（`.dt-toolbar`），把最大视口高度
 * 让给虚拟桌面舞台。
 */

import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Mic, Monitor, Moon, RefreshCw, SlidersHorizontal, Square, Volume2, VolumeX, X } from 'lucide-react';
import {
  desktopAppUrl,
  getActiveDesktopSession,
  getDesktopNarrationMode,
  interruptDesktopExecution,
  setDesktopNarrationMode,
  type DesktopNarrationMode,
} from '@/api/client';
import {
  agentReasonText,
  pickDefaultAgent,
  useAgentClients,
  type AgentClient,
} from '@/hooks/useAgentClients';
import { usePageStore } from '@/stores/pageStore';
import { useWebSocket } from '@/hooks/useWebSocket';
import EmptyState from '@/components/ui/EmptyState';
import './desktop.css';

/** 画布的三档状态：还在装载 / 装载完 / 装载失败。 */
type FrameState = 'loading' | 'ready' | 'error';
type ControlMode = 'observe' | 'takeover';
type VirtualAppKey = 'all' | 'term' | 'browser' | 'image' | 'video' | 'slide' | 'overlay';

interface NarrationModeMeta {
  shortLabel: string;
  costLabel: string;
  titleHint: string;
  matLlm: { text: string; cls: string };
  matTts: { text: string; cls: string };
  matCap: { text: string; cls: string };
  restoreDisabled: boolean;
  restoreLabel: string;
}

const NARRATION_MODE_META: Record<DesktopNarrationMode, NarrationModeMeta> = {
  broadcast: {
    shortLabel: '播报中',
    costLabel: '旁白 + 语音合成运行中（正常消耗）',
    titleHint: '播报中：正常生成旁白并播放语音',
    matLlm: { text: '运行中', cls: 'mc-val mc-val--on' },
    matTts: { text: '播放中', cls: 'mc-val mc-val--on' },
    matCap: { text: '显示中', cls: 'mc-val mc-val--on' },
    restoreDisabled: true,
    restoreLabel: '当前已处于默认「播报中」模式',
  },
  mute_audio: {
    shortLabel: '仅闭声',
    costLabel: '仅闭扬声器 · 仍消耗旁白生成额度',
    titleHint: '仅闭声：关闭扬声器但保留字幕（仍消耗旁白额度）',
    matLlm: { text: '运行中（耗额）', cls: 'mc-val mc-val--warn' },
    matTts: { text: '已静音', cls: 'mc-val mc-val--off' },
    matCap: { text: '静音字幕', cls: 'mc-val mc-val--warn' },
    restoreDisabled: false,
    restoreLabel: '一键恢复播报（开启声音 + 旁白）',
  },
  silent: {
    shortLabel: '完全静默',
    costLabel: '零消耗 · 旁白已暂停',
    titleHint: '完全静默：暂停后台旁白总结与语音合成，零 Token 消耗',
    matLlm: { text: '已暂停（零耗）', cls: 'mc-val mc-val--off' },
    matTts: { text: '已暂停', cls: 'mc-val mc-val--off' },
    matCap: { text: '已收起', cls: 'mc-val mc-val--off' },
    restoreDisabled: false,
    restoreLabel: '一键恢复播报（开启声音 + 旁白）',
  },
};

const VALID_NARRATION_MODES = new Set<DesktopNarrationMode>(['broadcast', 'mute_audio', 'silent']);

function parseNarrationMode(raw: unknown): DesktopNarrationMode | null {
  if (typeof raw === 'string' && VALID_NARRATION_MODES.has(raw as DesktopNarrationMode)) {
    return raw as DesktopNarrationMode;
  }
  return null;
}

const RESOLUTIONS = ['1920×1080', '1440×900', '1280×720'] as const;
const FPS_OPTIONS = ['30 fps', '60 fps', '15 fps'] as const;

const VIRTUAL_APPS: { key: VirtualAppKey; label: string; short: string }[] = [
  { key: 'all', label: 'All apps (Desktop)', short: 'All' },
  { key: 'term', label: 'Terminal', short: 'Terminal' },
  { key: 'browser', label: 'Chrome Browser', short: 'Browser' },
  { key: 'image', label: 'Image Preview', short: 'Preview' },
  { key: 'video', label: 'Video Player', short: 'Player' },
  { key: 'slide', label: 'Slide Layer', short: 'Slide' },
  { key: 'overlay', label: 'Progress Overlay', short: 'Overlay' },
];

const VIRTUAL_APP_KEYS = new Set<VirtualAppKey>(VIRTUAL_APPS.map((a) => a.key));

export default function DesktopPage() {
  const { t } = useTranslation();
  const sessionId = usePageStore((s) => s.desktopSessionId);
  const explicitSessionId = usePageStore((s) => s.desktopExplicitSessionId);
  const setDesktopSessionId = usePageStore((s) => s.setDesktopSessionId);
  const currentPage = usePageStore((s) => s.currentPage);
  const isActive = currentPage === 'desktop';
  const iframeRef = useRef<HTMLIFrameElement | null>(null);
  const userPickedAgentRef = useRef(false);
  const userPickedNarrationRef = useRef(false);
  const narrationReqSeqRef = useRef(0);
  const [frameState, setFrameState] = useState<FrameState>('loading');
  // 重新挂载 iframe 的钥匙：装载失败时人点「重新载入」，换掉 key 强制它重来一次。
  const [reloadKey, setReloadKey] = useState(0);
  const [resolution, setResolution] = useState<string>(RESOLUTIONS[0]);
  const [fps, setFps] = useState<string>(FPS_OPTIONS[0]);
  const [narrationMode, setNarrationMode] = useState<DesktopNarrationMode>('broadcast');
  const [drawerOpen, setDrawerOpen] = useState<boolean>(false);
  const [controlMode, setControlMode] = useState<ControlMode>('observe');
  const [soundUnlocked, setSoundUnlocked] = useState<boolean>(false);
  const [activeApp, setActiveApp] = useState<VirtualAppKey>('all');
  const [selectedAgent, setSelectedAgent] = useState<string>('');
  const [voiceListenMode, setVoiceListenMode] = useState<'idle' | 'ptt' | 'continuous'>('idle');
  const [voiceSpeaking, setVoiceSpeaking] = useState<boolean>(false);
  const [voiceTranscribing, setVoiceTranscribing] = useState<boolean>(false);
  const [voiceExecuting, setVoiceExecuting] = useState<boolean>(false);
  const [voiceTranscript, setVoiceTranscript] = useState<string>('');
  const [voiceTranscriptFinal, setVoiceTranscriptFinal] = useState<boolean>(true);
  const [voiceNotice, setVoiceNotice] = useState<string>('');
  const voiceHoldTimerRef = useRef<number | null>(null);
  const voicePttTriggeredRef = useRef<boolean>(false);
  const voiceCaptionClearTimerRef = useRef<number | null>(null);
  const voiceNoticeClearTimerRef = useRef<number | null>(null);
  const lastEscPressRef = useRef<number>(0);
  const configRef = useRef({
    resolution: RESOLUTIONS[0] as string,
    fps: FPS_OPTIONS[0] as string,
    narrationMode: 'broadcast' as DesktopNarrationMode,
    controlMode: 'observe' as ControlMode,
  });

  const {
    agents: rawAgents,
    fallbackDefault,
    mainDefault,
    loading: loadingAgents,
  } = useAgentClients(true);

  // **次序不再由前端写死。** 从前这里有一张 `DESKTOP_AGENT_PRIORITY`
  // （coreagent → claude → codex → agy → opencode），它把设置页里选好的默认主 Agent
  // 直接抢掉：人在设置里设了 codex，打开桌面看到的还是 coreagent。次序现在只有一个来源，
  // 就是后端那份投影；这里只按它排。
  const orderedAgents: AgentClient[] = useMemo(() => {
    const preferred = mainDefault?.agent_kernel ?? fallbackDefault;
    return [...rawAgents].sort((a, b) => {
      if (preferred) {
        const ra = a.agent_type === preferred ? 0 : 1;
        const rb = b.agent_type === preferred ? 0 : 1;
        if (ra !== rb) return ra - rb;
      }
      if (a.selectable !== b.selectable) return a.selectable ? -1 : 1;
      return a.agent_type.localeCompare(b.agent_type);
    });
  }, [rawAgents, mainDefault, fallbackDefault]);

  const selectableAgents = useMemo(
    () => orderedAgents.filter((a) => a.selectable),
    [orderedAgents]
  );

  // 导演 Agent 默认选中谁：设置页里的「默认主 Agent」。它现在挑不了时**照样选中它**
  // （它在清单里，只是不可挑），让顶栏显示成"当前就是这个、但它现在用不了"，
  // 而不是悄悄换一家顶上。
  const defaultPriorityAgent = useMemo(() => {
    const configured = mainDefault?.agent_kernel;
    if (configured && orderedAgents.some((a) => a.agent_type === configured)) return configured;
    return pickDefaultAgent(orderedAgents, fallbackDefault, mainDefault) ?? '';
  }, [mainDefault, orderedAgents, fallbackDefault]);

  // 默认那一家在人话里叫什么——提示条要写「默认 Codex 不可用」「下次回到 Codex」，
  // 光写内核代号，读的人还得自己翻译。
  const mainDisplayName = useMemo(
    () =>
      orderedAgents.find((a) => a.agent_type === mainDefault?.agent_kernel)?.display_name ??
      mainDefault?.agent_kernel ??
      '',
    [orderedAgents, mainDefault]
  );

  // 本次是否手动切出了默认：只有这个状态下才挂提示与「切回」。
  const isTempSwitch =
    Boolean(selectedAgent) &&
    Boolean(defaultPriorityAgent) &&
    selectedAgent !== defaultPriorityAgent;

  const src = desktopAppUrl(explicitSessionId);

  const { isConnected } = useWebSocket({ autoConnect: true });

  const postToStage = useCallback((payload: Record<string, unknown>) => {
    try {
      iframeRef.current?.contentWindow?.postMessage(payload, '*');
    } catch {
      // ignore transient errors before iframe document is ready
    }
  }, []);

  useEffect(() => {
    if (!defaultPriorityAgent) return;
    if (!selectedAgent) {
      setSelectedAgent(defaultPriorityAgent);
      if (frameState === 'ready') {
        postToStage({ type: 'frago:desktop-agent', agent: defaultPriorityAgent });
      }
    }
  }, [defaultPriorityAgent, selectedAgent, frameState, postToStage]);

  // 双向同步：接收画布内会话变更与全部顶部工具条状态（mode / narrationMode / narrator / soundUnlocked / app / agent）。
  useEffect(() => {
    const onMessage = (e: MessageEvent) => {
      const data = e.data;
      if (!data || typeof data !== 'object') return;
      if (data.type === 'frago:desktop-session') {
        const nextSid = typeof data.sessionId === 'string' && data.sessionId.trim() ? data.sessionId.trim() : null;
        setDesktopSessionId(nextSid, { clearExplicit: !!data.reset });
        if (typeof data.agent === 'string' && data.agent.trim() && !userPickedAgentRef.current) {
          setSelectedAgent(data.agent.trim());
        }
        return;
      }
      if (data.type === 'frago:desktop-state') {
        if (data.mode === 'observe' || data.mode === 'takeover') {
          configRef.current.controlMode = data.mode;
          setControlMode(data.mode);
        }
        const incomingMode =
          parseNarrationMode(data.narrationMode) ??
          (typeof data.narrator === 'boolean' ? (data.narrator ? 'broadcast' : 'mute_audio') : null);
        if (incomingMode && incomingMode !== configRef.current.narrationMode) {
          userPickedNarrationRef.current = true;
          configRef.current.narrationMode = incomingMode;
          setNarrationMode(incomingMode);
          const reqSeq = ++narrationReqSeqRef.current;
          setDesktopNarrationMode(incomingMode)
            .then((res) => {
              if (reqSeq !== narrationReqSeqRef.current) return;
              const saved = parseNarrationMode(res?.narration_mode);
              if (saved) {
                configRef.current.narrationMode = saved;
                setNarrationMode(saved);
              }
            })
            .catch(() => {
              // 保留前端态，由后续交互或刷新再同步
            });
        }
        if (typeof data.soundUnlocked === 'boolean') {
          setSoundUnlocked(data.soundUnlocked);
        }
        if (typeof data.app === 'string' && VIRTUAL_APP_KEYS.has(data.app as VirtualAppKey)) {
          setActiveApp(data.app as VirtualAppKey);
        }
        if (typeof data.resolution === 'string' && (RESOLUTIONS as readonly string[]).includes(data.resolution)) {
          configRef.current.resolution = data.resolution;
          setResolution(data.resolution);
        }
        if (typeof data.fps === 'string' && (FPS_OPTIONS as readonly string[]).includes(data.fps)) {
          configRef.current.fps = data.fps;
          setFps(data.fps);
        }
        if (typeof data.agent === 'string' && data.agent.trim() && !userPickedAgentRef.current) {
          setSelectedAgent(data.agent.trim());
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
    let cancelled = false;
    getDesktopNarrationMode()
      .then((res) => {
        if (cancelled || userPickedNarrationRef.current) return;
        const next = parseNarrationMode(res?.narration_mode);
        if (!next) return;
        configRef.current.narrationMode = next;
        setNarrationMode(next);
        postToStage({
          type: 'frago:desktop-config',
          resolution: configRef.current.resolution,
          fps: configRef.current.fps,
          narrationMode: next,
          narrator: next === 'broadcast',
          mode: configRef.current.controlMode,
        });
      })
      .catch(() => {
        // 挂载期瞬时错误保持默认 broadcast，不阻塞舞台
      });
    return () => {
      cancelled = true;
    };
  }, [postToStage]);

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

  useEffect(() => {
    postToStage({ type: 'frago:desktop-visibility', visible: isActive });
  }, [isActive, postToStage]);

  useEffect(() => {
    return () => {
      if (voiceHoldTimerRef.current !== null) window.clearTimeout(voiceHoldTimerRef.current);
      if (voiceCaptionClearTimerRef.current !== null) window.clearTimeout(voiceCaptionClearTimerRef.current);
      if (voiceNoticeClearTimerRef.current !== null) window.clearTimeout(voiceNoticeClearTimerRef.current);
    };
  }, []);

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
        // 友好通用快捷键：Alt + Space 切换持续语音指挥（兼容无右 Alt / 右 Ctrl 的紧凑键盘）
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

  // 装载兜底：iframe 的 onLoad 在少数失败路径上不会触发，超过一段时间仍没就绪，
  // 就按「连不上」呈现，别让人一直盯着转圈。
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

  const updateResolution = (next: string) => {
    configRef.current.resolution = next;
    setResolution(next);
    postToStage({
      type: 'frago:desktop-config',
      resolution: next,
      fps: configRef.current.fps,
      narrationMode: configRef.current.narrationMode,
      narrator: configRef.current.narrationMode === 'broadcast',
      mode: configRef.current.controlMode,
    });
  };

  const updateFps = (next: string) => {
    configRef.current.fps = next;
    setFps(next);
    postToStage({
      type: 'frago:desktop-config',
      resolution: configRef.current.resolution,
      fps: next,
      narrationMode: configRef.current.narrationMode,
      narrator: configRef.current.narrationMode === 'broadcast',
      mode: configRef.current.controlMode,
    });
  };

  const selectNarrationMode = (next: DesktopNarrationMode) => {
    userPickedNarrationRef.current = true;
    configRef.current.narrationMode = next;
    setNarrationMode(next);
    postToStage({
      type: 'frago:desktop-config',
      resolution: configRef.current.resolution,
      fps: configRef.current.fps,
      narrationMode: next,
      narrator: next === 'broadcast',
      mode: configRef.current.controlMode,
    });
    const reqSeq = ++narrationReqSeqRef.current;
    setDesktopNarrationMode(next)
      .then((res) => {
        if (reqSeq !== narrationReqSeqRef.current) return;
        const saved = parseNarrationMode(res?.narration_mode);
        if (saved && saved !== configRef.current.narrationMode) {
          configRef.current.narrationMode = saved;
          setNarrationMode(saved);
          postToStage({
            type: 'frago:desktop-config',
            resolution: configRef.current.resolution,
            fps: configRef.current.fps,
            narrationMode: saved,
            narrator: saved === 'broadcast',
            mode: configRef.current.controlMode,
          });
        }
      })
      .catch(() => {
        // 保持当前选中态，不强行回弹
      });
  };

  const updateControlMode = (next: ControlMode) => {
    configRef.current.controlMode = next;
    setControlMode(next);
    postToStage({
      type: 'frago:desktop-config',
      resolution: configRef.current.resolution,
      fps: configRef.current.fps,
      narrationMode: configRef.current.narrationMode,
      narrator: configRef.current.narrationMode === 'broadcast',
      mode: next,
    });
  };

  const unlockAudio = () => {
    setSoundUnlocked(true);
    postToStage({ type: 'frago:desktop-unlock-audio', unlocked: true });
  };

  const selectVirtualApp = (next: VirtualAppKey) => {
    setActiveApp(next);
    postToStage({ type: 'frago:desktop-app', app: next });
  };

  const selectOperatorAgent = (nextAgent: string) => {
    if (!nextAgent) return;
    userPickedAgentRef.current = true;
    setSelectedAgent(nextAgent);
    postToStage({ type: 'frago:desktop-agent', agent: nextAgent });
  };

  // 顶部语音指挥控件：单击切换持续监听，长按 (>220ms) 触发按住对讲（PTT），松手即发
  const handleVoicePointerDown = () => {
    voicePttTriggeredRef.current = false;
    if (voiceHoldTimerRef.current !== null) {
      window.clearTimeout(voiceHoldTimerRef.current);
    }
    voiceHoldTimerRef.current = window.setTimeout(() => {
      voiceHoldTimerRef.current = null;
      voicePttTriggeredRef.current = true;
      setVoiceListenMode('ptt');
      postToStage({ type: 'frago:desktop-voice-cmd', action: 'ptt-start' });
    }, 220);
  };

  const handleVoicePointerUp = () => {
    if (voiceHoldTimerRef.current !== null) {
      window.clearTimeout(voiceHoldTimerRef.current);
      voiceHoldTimerRef.current = null;
    }
    if (voicePttTriggeredRef.current) {
      voicePttTriggeredRef.current = false;
      setVoiceListenMode('idle');
      postToStage({ type: 'frago:desktop-voice-cmd', action: 'ptt-stop' });
      return;
    }
    postToStage({ type: 'frago:desktop-voice-cmd', action: 'toggle-continuous' });
  };

  const handleVoicePointerCancel = () => {
    if (voiceHoldTimerRef.current !== null) {
      window.clearTimeout(voiceHoldTimerRef.current);
      voiceHoldTimerRef.current = null;
    }
    if (voicePttTriggeredRef.current) {
      voicePttTriggeredRef.current = false;
      setVoiceListenMode('idle');
      postToStage({ type: 'frago:desktop-voice-cmd', action: 'ptt-stop' });
    }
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
      ? '说话中…'
      : voiceListenMode === 'continuous'
        ? '聆听中，请直接说话'
        : voiceTranscribing
          ? '识别中…'
          : voiceSpeaking
            ? '播报中…'
            : '正在执行…');

  const selectedAgentObj = orderedAgents.find((a) => a.agent_type === selectedAgent);

  const narrationMeta = NARRATION_MODE_META[narrationMode];

  // 状态栏文案：服务没连上时先说服务，再说桌面本身。
  const status = !isConnected
    ? { tone: 'error' as const, pillClass: 'warn', label: t('desktop.statusDisconnected', 'Disconnected') }
    : frameState === 'loading'
      ? { tone: 'running' as const, pillClass: '', label: t('desktop.statusLoading', 'Loading') }
      : frameState === 'error'
        ? { tone: 'error' as const, pillClass: 'warn', label: t('desktop.statusError', 'Failed to load') }
        : { tone: 'done' as const, pillClass: 'ok', label: t('desktop.statusConnected', 'Connected') };

  const showCanvas = isConnected && frameState === 'ready';

  return (
    <div className="dt-page">
      <header className="ui-page-header ph">
        <div className="ui-page-header-titles">
          <h1 className="ui-page-header-title">{t('sidebar.nav.desktop')}</h1>
          <span className="ui-page-header-meta font-mono">
            {sessionId
              ? `/app/agent_os?userInput=true&session=${sessionId.slice(0, 8)}…`
              : t('desktop.subtitle', 'Virtual desktop for the agent to work in')}
          </span>
        </div>
        <div className="ui-page-header-actions flex-wrap gap-1.5">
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
          <select
            className="dt-select"
            aria-label={t('desktop.resolution', { defaultValue: 'Resolution' })}
            value={resolution}
            onChange={(e) => updateResolution(e.target.value)}
          >
            {RESOLUTIONS.map((r) => (
              <option key={r} value={r}>
                {r}
              </option>
            ))}
          </select>
          <select
            className="dt-select"
            aria-label={t('desktop.fps', { defaultValue: 'FPS' })}
            value={fps}
            onChange={(e) => updateFps(e.target.value)}
          >
            {FPS_OPTIONS.map((f) => (
              <option key={f} value={f}>
                {f}
              </option>
            ))}
          </select>
          <div
            className="mode-seg-group"
            role="radiogroup"
            aria-label="虚拟桌面播报模式"
            data-testid="desktop-narration-mode"
          >
            <button
              type="button"
              className={`mode-seg-pill ${narrationMode === 'broadcast' ? 'is-active' : ''}`}
              role="radio"
              aria-checked={narrationMode === 'broadcast'}
              data-mode="broadcast"
              onClick={() => selectNarrationMode('broadcast')}
              title={NARRATION_MODE_META.broadcast.titleHint}
            >
              <Volume2 size={12} />
              <span>播报中</span>
            </button>
            <button
              type="button"
              className={`mode-seg-pill ${narrationMode === 'mute_audio' ? 'is-active' : ''}`}
              role="radio"
              aria-checked={narrationMode === 'mute_audio'}
              data-mode="mute_audio"
              onClick={() => selectNarrationMode('mute_audio')}
              title={NARRATION_MODE_META.mute_audio.titleHint}
            >
              <VolumeX size={12} />
              <span>仅闭声</span>
            </button>
            <button
              type="button"
              className={`mode-seg-pill ${narrationMode === 'silent' ? 'is-active' : ''}`}
              role="radio"
              aria-checked={narrationMode === 'silent'}
              data-mode="silent"
              onClick={() => selectNarrationMode('silent')}
              title={NARRATION_MODE_META.silent.titleHint}
            >
              <Moon size={12} />
              <span>完全静默</span>
            </button>
          </div>
          <div
            className="cost-meter-pill"
            data-mode={narrationMode}
            data-testid="desktop-cost-meter"
            role="status"
          >
            <span className="pulse-dot" />
            <span>{narrationMeta.costLabel}</span>
          </div>
          <button
            type="button"
            className={`dt-compact-btn ${drawerOpen ? 'dt-compact-btn--on' : ''}`}
            aria-expanded={drawerOpen}
            data-testid="desktop-drawer-toggle"
            onClick={() => setDrawerOpen((prev) => !prev)}
          >
            <SlidersHorizontal size={12} />
            <span>桌面设置</span>
          </button>
          <div className="ui-seg-group" role="group" aria-label={t('desktop.controlMode', { defaultValue: 'Control mode' })}>
            <button
              type="button"
              className={`ui-seg-pill ${controlMode === 'observe' ? 'ui-seg-pill--active' : ''}`}
              onClick={() => updateControlMode('observe')}
              aria-pressed={controlMode === 'observe'}
            >
              {t('desktop.observe', { defaultValue: 'Observe' })}
            </button>
            <button
              type="button"
              className={`ui-seg-pill ${controlMode === 'takeover' ? 'ui-seg-pill--active' : ''}`}
              onClick={() => updateControlMode('takeover')}
              aria-pressed={controlMode === 'takeover'}
            >
              {t('desktop.takeover', { defaultValue: 'Takeover' })}
            </button>
          </div>
          <button
            type="button"
            className="ui-icon-btn"
            onClick={reload}
            title={t('desktop.reload', 'Reload desktop')}
            aria-label={t('desktop.reload', 'Reload desktop')}
          >
            <RefreshCw size={15} strokeWidth={1.75} />
          </button>
          <button
            type="button"
            className={`dt-compact-btn ${soundUnlocked ? 'dt-compact-btn--on' : ''}`}
            onClick={unlockAudio}
            aria-pressed={soundUnlocked}
            data-testid="desktop-audio-unlock"
          >
            {soundUnlocked ? 'Audio Ready' : 'Unlock'}
          </button>
        </div>
      </header>

      <div
        className="dt-toolbar flex shrink-0 flex-wrap items-center gap-2 border-b border-border-color bg-bg-secondary px-[20px] py-[6px]"
        data-testid="desktop-compact-toolbar"
      >
        <div className="ui-seg-group" role="group" aria-label={t('desktop.virtualAppSwitcher', { defaultValue: 'Virtual app view' })}>
          {VIRTUAL_APPS.map((app) => (
            <button
              key={app.key}
              type="button"
              className={`ui-seg-pill ${activeApp === app.key ? 'ui-seg-pill--active' : ''}`}
              onClick={() => selectVirtualApp(app.key)}
              aria-pressed={activeApp === app.key}
            >
              {t(`desktop.apps.${app.key}`, { defaultValue: app.short })}
            </button>
          ))}
        </div>

        <div className="dt-agent-selector ml-auto flex items-center gap-2" data-testid="desktop-agent-selector">
          <button
            type="button"
            className={`dt-voice-mic-btn ${
              voiceListenMode === 'continuous'
                ? 'is-listening'
                : voiceListenMode === 'ptt'
                  ? 'is-speaking'
                  : ''
            }`}
            data-testid="desktop-voice-trigger"
            data-listen-mode={voiceListenMode}
            onPointerDown={handleVoicePointerDown}
            onPointerUp={handleVoicePointerUp}
            onPointerLeave={handleVoicePointerCancel}
            onPointerCancel={handleVoicePointerCancel}
            title="单击开启聆听，长按说话（快捷键：Alt+Space）"
            aria-pressed={voiceListenMode !== 'idle'}
          >
            {voiceListenMode !== 'idle' ? (
              <span className="dt-voice-pulse-dot" aria-hidden="true" />
            ) : null}
            <Mic size={12} />
            <span>
              {voiceListenMode === 'continuous'
                ? '聆听中'
                : voiceListenMode === 'ptt'
                  ? '说话中'
                  : voiceTranscribing
                    ? '识别中…'
                    : '语音指挥'}
            </span>
          </button>
          <span className="text-[11px] font-medium text-text-muted">
            {t('desktop.agentLabel', { defaultValue: 'Agent' })}
          </span>
          <select
            className="dt-select dt-select--sm dt-select--agent"
            aria-label={t('desktop.operatorAgent', { defaultValue: 'Operator Agent' })}
            data-testid="desktop-agent-select"
            value={selectedAgent}
            onChange={(e) => selectOperatorAgent(e.target.value)}
            disabled={orderedAgents.length > 0 && selectableAgents.length === 0}
            title={
              selectedAgentObj && !selectedAgentObj.selectable && selectedAgentObj.reason
                ? (agentReasonText(selectedAgentObj.reason) ?? selectedAgentObj.reason)
                : t('desktop.operatorAgentHint', { defaultValue: 'Select desktop-operator agent kernel' })
            }
          >
            {orderedAgents.length === 0 ? (
              <option value="">
                {loadingAgents
                  ? t('desktop.agentsLoading', { defaultValue: 'Probing agents…' })
                  : t('desktop.agentAuto', { defaultValue: 'Auto' })}
              </option>
            ) : (
              <>
                {selectableAgents.length === 0 && (
                  <option value="" disabled>
                    {t('desktop.noAgentAvailable', { defaultValue: 'No available agent' })}
                  </option>
                )}
                {orderedAgents.map((a) => {
                  const reason = !a.selectable && a.reason ? agentReasonText(a.reason) : null;
                  // 失效的当前值照样可选（要回显它），其余用不了的一律置灰——
                  // 与设置页那条规矩同源：从源头杜绝「选完再弹拒绝」的无效交互。
                  const isCurrent = a.agent_type === defaultPriorityAgent;
                  return (
                    <option
                      key={a.agent_type}
                      value={a.agent_type}
                      disabled={!a.selectable && !isCurrent}
                      title={reason ?? undefined}
                    >
                      {a.display_name}
                      {reason ? ` — ${reason}` : ''}
                    </option>
                  );
                })}
              </>
            )}
          </select>
          {/* 默认态整段不出现；两种异常各说各的：
              ① 还跟着默认、而那个默认现在用不了 —— 说清是哪一家不可用，给「前往设置」；
              ② 本次临时切走了 —— 说清下次会回到谁，给「切回」。
              两者互斥：已经临时切走时，默认那家可不可用已经不是这一栏的事了。 */}
          {mainDefault?.blocked && !isTempSwitch ? (
            <span
              data-testid="desktop-agent-stale"
              className="text-[11px] text-text-muted"
              title={agentReasonText(mainDefault.block_reason) ?? undefined}
            >
              {t('desktop.agentStale', { name: mainDisplayName, defaultValue: 'Default unavailable' })}
            </span>
          ) : null}
          {mainDefault?.blocked && !isTempSwitch ? (
            <a
              data-testid="desktop-agent-goto-settings"
              href="#/settings?tab=general"
              className="text-[11px] text-accent-primary hover:underline"
            >
              {t('desktop.agentGotoSettings', { defaultValue: 'Settings' })}
            </a>
          ) : null}
          {isTempSwitch ? (
            <>
              <span data-testid="desktop-agent-temp" className="text-[11px] text-text-muted">
                {t('desktop.agentTemp', {
                  name: mainDisplayName,
                  defaultValue: 'Switched for this session',
                })}
              </span>
              <button
                type="button"
                data-testid="desktop-agent-revert"
                onClick={() => selectOperatorAgent(defaultPriorityAgent)}
                className="text-[11px] text-text-muted underline-offset-2 hover:text-text-secondary hover:underline"
              >
                {t('desktop.agentRevert', { defaultValue: 'Back to default' })}
              </button>
            </>
          ) : null}
        </div>
      </div>

      <div className="aos-workspace-split">
        <div className="dt-stage">
          {/* iframe 一直在 DOM 里（切走不卸载是这一页的既有约定），但没就绪时
              藏起来，让下面的占位容器说话。 */}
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
              postToStage({
                type: 'frago:desktop-config',
                resolution: configRef.current.resolution,
                fps: configRef.current.fps,
                narrationMode: configRef.current.narrationMode,
                narrator: configRef.current.narrationMode === 'broadcast',
                mode: configRef.current.controlMode,
              });
              postToStage({
                type: 'frago:desktop-app',
                app: activeApp,
              });
              if (selectedAgent) {
                postToStage({
                  type: 'frago:desktop-agent',
                  agent: selectedAgent,
                });
              }
              if (soundUnlocked) {
                postToStage({
                  type: 'frago:desktop-unlock-audio',
                  unlocked: true,
                });
              }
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
                  title="停止当前操作并静音（双击 Esc）"
                >
                  <Square size={9} fill="currentColor" />
                  <span>停止</span>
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
                    ? t('desktop.offlineTitle', 'Desktop is not connected')
                    : frameState === 'error'
                      ? t('desktop.errorTitle', 'The desktop did not load')
                      : t('desktop.loadingTitle', 'Starting the desktop…')
                }
                description={
                  !isConnected
                    ? t(
                        'desktop.offlineDesc',
                        'Waiting for the local frago service. It will come back on its own once the service is running.'
                      )
                    : frameState === 'error'
                      ? t('desktop.errorDesc', 'Try reloading; if it keeps failing, check that the local service is running.')
                      : t('desktop.loadingDesc', 'The canvas appears here as soon as it is ready.')
                }
                action={
                  frameState === 'error' || !isConnected ? (
                    <button type="button" className="page-header-btn" onClick={reload}>
                      <RefreshCw size={14} strokeWidth={1.75} />
                      {t('desktop.reload', 'Reload desktop')}
                    </button>
                  ) : undefined
                }
              />
            </div>
          )}
        </div>

        <aside
          className={`aos-settings-drawer ${drawerOpen ? '' : 'is-closed'}`}
          data-testid="desktop-settings-drawer"
          aria-label="桌面设置面板"
        >
          <div className="aos-drawer-head">
            <span className="aos-drawer-title">桌面旁白与消耗设置</span>
            <button
              type="button"
              className="aos-drawer-close"
              title="收起设置面板"
              aria-label="收起设置面板"
              onClick={() => setDrawerOpen(false)}
            >
              <X size={14} />
            </button>
          </div>
          <div className="aos-drawer-body">
            <div>
              <div className="aos-sec-head">
                <span className="aos-sec-title">主持人播报模式</span>
                <span className="aos-sec-sub">与顶部控制栏实时同步</span>
              </div>
              <div className="mode-radio-list" role="radiogroup" aria-label="主持人播报模式详细选择">
                <button
                  type="button"
                  className={`mode-radio-card ${narrationMode === 'broadcast' ? 'is-selected' : ''}`}
                  role="radio"
                  aria-checked={narrationMode === 'broadcast'}
                  data-mode="broadcast"
                  data-testid="drawer-mode-broadcast"
                  onClick={() => selectNarrationMode('broadcast')}
                >
                  <span className="radio-dot" />
                  <div className="mrc-body">
                    <div className="mrc-top">
                      <span className="mrc-title">
                        <Volume2 size={12} />
                        播报中（声音+旁白）
                      </span>
                      <span className="mrc-badge mrc-badge--green">正常消耗</span>
                    </div>
                    <div className="mrc-desc">实时生成操作旁白、滚动字幕并播放语音，适合演示录屏与语音陪伴。</div>
                  </div>
                </button>
                <button
                  type="button"
                  className={`mode-radio-card ${narrationMode === 'mute_audio' ? 'is-selected' : ''}`}
                  role="radio"
                  aria-checked={narrationMode === 'mute_audio'}
                  data-mode="mute_audio"
                  data-testid="drawer-mode-mute_audio"
                  onClick={() => selectNarrationMode('mute_audio')}
                >
                  <span className="radio-dot" />
                  <div className="mrc-body">
                    <div className="mrc-top">
                      <span className="mrc-title">
                        <VolumeX size={12} />
                        仅闭声（看字幕，不发声）
                      </span>
                      <span className="mrc-badge mrc-badge--amber">仍消耗旁白额度</span>
                    </div>
                    <div className="mrc-desc">只关闭扬声器，后台仍持续总结画面并显示实时字幕，适合开会或深夜看字幕。</div>
                  </div>
                </button>
                <button
                  type="button"
                  className={`mode-radio-card ${narrationMode === 'silent' ? 'is-selected' : ''}`}
                  role="radio"
                  aria-checked={narrationMode === 'silent'}
                  data-mode="silent"
                  data-testid="drawer-mode-silent"
                  onClick={() => selectNarrationMode('silent')}
                >
                  <span className="radio-dot" />
                  <div className="mrc-body">
                    <div className="mrc-top">
                      <span className="mrc-title">
                        <Moon size={12} />
                        完全静默（零消耗，暂停旁白）
                      </span>
                      <span className="mrc-badge mrc-badge--info">零 Token 消耗</span>
                    </div>
                    <div className="mrc-desc">彻底暂停后台旁白总结与语音合成，舞台安静执行任务，不产生任何模型费用。</div>
                  </div>
                </button>
              </div>
            </div>

            <div>
              <div className="aos-sec-head">
                <span className="aos-sec-title">后台链路与能力状态</span>
                <span className="aos-sec-sub">随模式即时切换</span>
              </div>
              <div className="matrix-card">
                <div className="matrix-grid">
                  <div className="matrix-cell">
                    <span className="mc-label">大模型旁白</span>
                    <span className={narrationMeta.matLlm.cls}>{narrationMeta.matLlm.text}</span>
                  </div>
                  <div className="matrix-cell">
                    <span className="mc-label">语音合成 TTS</span>
                    <span className={narrationMeta.matTts.cls}>{narrationMeta.matTts.text}</span>
                  </div>
                  <div className="matrix-cell">
                    <span className="mc-label">画面字幕条</span>
                    <span className={narrationMeta.matCap.cls}>{narrationMeta.matCap.text}</span>
                  </div>
                </div>
              </div>
            </div>

            <div className="flex flex-col gap-2">
              <button
                type="button"
                className="btn-primary-full"
                data-testid="drawer-restore-broadcast"
                disabled={narrationMeta.restoreDisabled}
                onClick={() => selectNarrationMode('broadcast')}
              >
                <Volume2 size={13} />
                <span>{narrationMeta.restoreLabel}</span>
              </button>
              <div className="aos-drawer-footnote">
                切换后立即同步至桌面舞台并持久化至服务端配置，刷新或重连后保持生效；不影响右下角导演对话与视频录制显式配音。
              </div>
            </div>
          </div>
        </aside>
      </div>
    </div>
  );
}
