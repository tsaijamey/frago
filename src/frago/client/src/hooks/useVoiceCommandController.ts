/**
 * useVoiceCommandController — WebUI 共享的会话解耦实时语音指挥控制器。
 *
 * 严格遵守阶段 4 复用与隔离契约：
 * - 后端 100% 复用既有的 `GET /api/workbench/desktop-voice/capabilities` 与
 *   `POST /api/workbench/desktop-voice/transcribe`（强制 `auto_send: false`）；
 * - 绝不强行 `ensure_stage_up()`，绝不把普通主会话注册到 `desktop-operator` 名下；
 * - 内置 8 秒回声门控窗口（防扬声器回灌）、120 秒静默休眠与双击 Esc `<100ms` 急停；
 * - 转写出的最终文本经 `onTranscript` 交给调用方走 L2 统一发送网关入账当前锁死会话。
 */

import { useCallback, useEffect, useRef, useState } from 'react';

const API_BASE_URL = import.meta.env.VITE_API_URL || '';
const ECHO_WINDOW_MS = 8_000;
const SILENCE_SLEEP_MS = 120_000;
const DOUBLE_ESC_WINDOW_MS = 600;

export interface VoiceCapabilities {
  tier?: number;
  stt_backend?: string;
  browser_stt_fallback?: boolean;
  tts_available?: boolean;
}

export interface UseVoiceCommandControllerOptions {
  /** 仅当前台激活时响应 Alt+Space 与双击 Esc 急停。 */
  active: boolean;
  /** 归属会话 ID（仅作诊断与透传标识，绝不触发 desktop-operator 派发）。 */
  sessionId: string;
  /** 转写最终文本后交由宿主走 L2 统一发送网关。 */
  onTranscript: (text: string) => void | Promise<void>;
  /** 是否有外部自动化动作批正在执行（用于判定第 1 层双击 Esc 急停是否需要接管）。 */
  hasRunningWork?: boolean;
  /** 触发急停（双击 Esc 或点「停止」钮）时立即中止动作批与在途语音。 */
  onEmergencyAbort?: () => void;
  language?: string;
}

export interface VoiceCommandControllerState {
  listening: boolean;
  transcribing: boolean;
  transcript: string;
  abortedFlash: boolean;
  capabilities: VoiceCapabilities | null;
  toggleListening: () => void;
  stopListening: () => void;
  emergencyAbort: () => void;
  /** 提交一段 base64 音频至复用前厅 `transcribe(auto_send=false)`（单测与录音回退共用）。 */
  transcribeAudioBase64: (audioBase64: string, mimeType?: string) => Promise<string>;
  /** 记录近期播报文本，8 秒短窗内自动过滤扬声器回声。 */
  recordSpokenEcho: (text: string) => void;
}

interface SpeechRecognitionLike {
  lang: string;
  continuous: boolean;
  interimResults: boolean;
  onresult: ((ev: { results: ArrayLike<ArrayLike<{ transcript: string }> & { isFinal?: boolean }> }) => void) | null;
  onerror: (() => void) | null;
  onend: (() => void) | null;
  start: () => void;
  stop: () => void;
  abort: () => void;
}

function normalizeEcho(text: string): string {
  return text.toLowerCase().replace(/[\s\p{P}\p{S}]+/gu, '');
}

export function isLikelyEcho(
  candidate: string,
  recentEchoes: Array<{ norm: string; at: number }>,
  nowMs = Date.now()
): boolean {
  const norm = normalizeEcho(candidate);
  if (!norm) return false;
  for (const item of recentEchoes) {
    if (nowMs - item.at > ECHO_WINDOW_MS) continue;
    if (item.norm && (item.norm.includes(norm) || norm.includes(item.norm))) {
      return true;
    }
  }
  return false;
}

export function useVoiceCommandController({
  active,
  sessionId,
  onTranscript,
  hasRunningWork = false,
  onEmergencyAbort,
  language = 'zh-CN',
}: UseVoiceCommandControllerOptions): VoiceCommandControllerState {
  const [listening, setListening] = useState(false);
  const [transcribing, setTranscribing] = useState(false);
  const [transcript, setTranscript] = useState('');
  const [abortedFlash, setAbortedFlash] = useState(false);
  const [capabilities, setCapabilities] = useState<VoiceCapabilities | null>(null);

  const recognitionRef = useRef<SpeechRecognitionLike | null>(null);
  const recentEchoesRef = useRef<Array<{ norm: string; at: number }>>([]);
  const silenceTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const captionTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const abortFlashTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const lastEscAtRef = useRef<number>(0);

  const onTranscriptRef = useRef(onTranscript);
  onTranscriptRef.current = onTranscript;
  const onEmergencyAbortRef = useRef(onEmergencyAbort);
  onEmergencyAbortRef.current = onEmergencyAbort;

  const clearTimers = useCallback(() => {
    if (silenceTimerRef.current) {
      clearTimeout(silenceTimerRef.current);
      silenceTimerRef.current = null;
    }
    if (captionTimerRef.current) {
      clearTimeout(captionTimerRef.current);
      captionTimerRef.current = null;
    }
  }, []);

  const recordSpokenEcho = useCallback((text: string) => {
    const norm = normalizeEcho(text);
    if (!norm) return;
    const now = Date.now();
    recentEchoesRef.current = [
      ...recentEchoesRef.current.filter((e) => now - e.at <= ECHO_WINDOW_MS),
      { norm, at: now },
    ];
  }, []);

  const stopListening = useCallback(() => {
    clearTimers();
    const rec = recognitionRef.current;
    recognitionRef.current = null;
    if (rec) {
      try {
        rec.stop();
      } catch {
        /* ignore stop errors */
      }
    }
    setListening(false);
  }, [clearTimers]);

  const emergencyAbort = useCallback(() => {
    clearTimers();
    const rec = recognitionRef.current;
    recognitionRef.current = null;
    if (rec) {
      try {
        rec.abort();
      } catch {
        /* ignore abort errors */
      }
    }
    if (typeof window !== 'undefined' && 'speechSynthesis' in window) {
      try {
        window.speechSynthesis.cancel();
      } catch {
        /* ignore tts cancel errors */
      }
    }
    setListening(false);
    setTranscribing(false);
    setTranscript('');
    setAbortedFlash(true);
    if (abortFlashTimerRef.current) clearTimeout(abortFlashTimerRef.current);
    abortFlashTimerRef.current = setTimeout(() => setAbortedFlash(false), 1800);
    onEmergencyAbortRef.current?.();
  }, [clearTimers]);

  const dispatchCleanTranscript = useCallback((rawText: string) => {
    const clean = rawText.trim();
    if (!clean) return;
    if (isLikelyEcho(clean, recentEchoesRef.current)) return;
    setTranscript(clean);
    if (captionTimerRef.current) clearTimeout(captionTimerRef.current);
    captionTimerRef.current = setTimeout(() => setTranscript(''), 4200);
    void onTranscriptRef.current(clean);
  }, []);

  const transcribeAudioBase64 = useCallback(
    async (audioBase64: string, mimeType = 'audio/webm'): Promise<string> => {
      setTranscribing(true);
      try {
        // 严格复用既有三档零密钥语音前厅，且强制 auto_send=false，绝不污染 desktop-operator
        const res = await fetch(`${API_BASE_URL}/api/workbench/desktop-voice/transcribe`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            audio_base64: audioBase64,
            mime_type: mimeType,
            language,
            session_id: sessionId,
            auto_send: false,
          }),
        });
        if (!res.ok) return '';
        const body = (await res.json()) as { text?: string };
        const text = typeof body?.text === 'string' ? body.text.trim() : '';
        if (text) {
          dispatchCleanTranscript(text);
        }
        return text;
      } catch {
        return '';
      } finally {
        setTranscribing(false);
      }
    },
    [language, sessionId, dispatchCleanTranscript]
  );

  const probeCapabilities = useCallback(async () => {
    try {
      const res = await fetch(`${API_BASE_URL}/api/workbench/desktop-voice/capabilities`);
      if (!res.ok) return;
      const data = (await res.json()) as VoiceCapabilities;
      setCapabilities(data);
    } catch {
      /* capabilities probe is best-effort */
    }
  }, []);

  const startListening = useCallback(() => {
    void probeCapabilities();
    setListening(true);
    setAbortedFlash(false);

    if (silenceTimerRef.current) clearTimeout(silenceTimerRef.current);
    silenceTimerRef.current = setTimeout(() => {
      stopListening();
    }, SILENCE_SLEEP_MS);

    const w = window as unknown as {
      SpeechRecognition?: new () => SpeechRecognitionLike;
      webkitSpeechRecognition?: new () => SpeechRecognitionLike;
    };
    const Ctor = w.SpeechRecognition || w.webkitSpeechRecognition;
    if (!Ctor) return;

    try {
      const rec = new Ctor();
      rec.lang = language;
      rec.continuous = true;
      rec.interimResults = true;
      rec.onresult = (ev) => {
        if (silenceTimerRef.current) {
          clearTimeout(silenceTimerRef.current);
          silenceTimerRef.current = setTimeout(() => stopListening(), SILENCE_SLEEP_MS);
        }
        const len = ev.results.length;
        if (!len) return;
        const last = ev.results[len - 1];
        const text = last?.[0]?.transcript?.trim() ?? '';
        if (!text) return;
        if (last.isFinal) {
          dispatchCleanTranscript(text);
        } else {
          setTranscript(text);
        }
      };
      rec.onerror = () => {
        setListening(false);
      };
      rec.onend = () => {
        if (recognitionRef.current === rec) {
          recognitionRef.current = null;
          setListening(false);
        }
      };
      recognitionRef.current = rec;
      rec.start();
    } catch {
      /* fallback keeps listening UI active until stopped or audio submitted */
    }
  }, [probeCapabilities, language, stopListening, dispatchCleanTranscript]);

  const toggleListening = useCallback(() => {
    if (listening) {
      stopListening();
    } else {
      startListening();
    }
  }, [listening, stopListening, startListening]);

  // 失活（切会话或收起浮层）时立刻静默休眠
  useEffect(() => {
    if (!active && listening) {
      stopListening();
    }
  }, [active, listening, stopListening]);

  // 全局 Alt+Space 切换语音与双击 Esc <100ms 急停（仅在前台激活时生效）
  useEffect(() => {
    if (!active) return;
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.altKey && e.code === 'Space' && !e.repeat) {
        e.preventDefault();
        toggleListening();
        return;
      }
      if (e.key === 'Escape' && !e.repeat) {
        // 四层 Esc 退阶第 1 层：仅在正在语音聆听/转写或自动化动作批运行时抢占为亚秒急停
        if (!listening && !transcribing && !hasRunningWork) {
          lastEscAtRef.current = 0;
          return;
        }
        const now = Date.now();
        if (now - lastEscAtRef.current <= DOUBLE_ESC_WINDOW_MS) {
          lastEscAtRef.current = 0;
          e.preventDefault();
          emergencyAbort();
        } else {
          lastEscAtRef.current = now;
        }
      }
    };
    window.addEventListener('keydown', onKeyDown, true);
    return () => window.removeEventListener('keydown', onKeyDown, true);
  }, [active, listening, transcribing, hasRunningWork, toggleListening, emergencyAbort]);

  useEffect(() => {
    return () => {
      clearTimers();
      if (abortFlashTimerRef.current) clearTimeout(abortFlashTimerRef.current);
      if (recognitionRef.current) {
        try {
          recognitionRef.current.abort();
        } catch {
          /* ignore */
        }
      }
    };
  }, [clearTimers]);

  return {
    listening,
    transcribing,
    transcript,
    abortedFlash,
    capabilities,
    toggleListening,
    stopListening,
    emergencyAbort,
    transcribeAudioBase64,
    recordSpokenEcho,
  };
}
