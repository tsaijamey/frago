/**
 * 阶段 4 门禁单测：共享虚拟鼠标/聚光灯、同源 DOM 动作桥、双击 Esc <100ms 亚秒急停、
 * 会话解耦语音控制器（auto_send=false + 回声过滤 + L2 发送）与一键升级完整虚拟桌面。
 */

import { act, fireEvent, render, renderHook, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import * as sessionCommands from '@/commands/sessionCommands';
import { getWebSocketClient, MessageType, type WebSocketMessage } from '@/api/websocket';
import { getSessionSyncEngine, resetSessionSyncEngine } from '@/services/sessionSyncEngine';
import { usePageStore } from '@/stores/pageStore';
import { useSessionLedgerStore } from '@/stores/sessionLedgerStore';
import { isLikelyEcho, useVoiceCommandController } from '@/hooks/useVoiceCommandController';
import { executeRecipeDomActionBatch } from '@/utils/recipeDomActionBridge';
import { RECIPE_OVERLAY_FIRST_TIP_KEY } from '@/utils/recipeOverlayBridge';
import SessionRecipeOverlay, { type SessionRecipeOverlayRecord } from '../SessionRecipeOverlay';

const BASE_RECORD: SessionRecipeOverlayRecord = {
  sessionId: 'sess-p4',
  recipeName: 'frago_text_studio',
  recipeTitle: '文本工作台',
  slot: 'default',
  minimized: false,
  openedAt: 1_700_000_000_000,
};

describe('阶段 4 · 共享虚拟鼠标、动作桥、解耦语音与一键升级桌面', () => {
  let wsHandlers: Map<string, Array<(msg: WebSocketMessage) => void>>;

  beforeEach(() => {
    window.localStorage.setItem(RECIPE_OVERLAY_FIRST_TIP_KEY, '1');
    useSessionLedgerStore.getState().reset();
    resetSessionSyncEngine();
    wsHandlers = new Map();
    const ws = getWebSocketClient();
    vi.spyOn(ws, 'on').mockImplementation((type, handler) => {
      const list = wsHandlers.get(type) ?? [];
      list.push(handler);
      wsHandlers.set(type, list);
      return () => {
        wsHandlers.set(
          type,
          (wsHandlers.get(type) ?? []).filter((h) => h !== handler)
        );
      };
    });
    vi.spyOn(ws, 'onConnect').mockImplementation(() => () => {});
    vi.spyOn(ws, 'onDisconnect').mockImplementation(() => () => {});
  });

  afterEach(() => {
    resetSessionSyncEngine();
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it('同源动作桥驱动共享虚拟光标点击同源 DOM 并高亮聚光灯，双击 Esc <100ms 急停', async () => {
    const engine = getSessionSyncEngine();
    engine.start();

    render(
      <SessionRecipeOverlay
        boundSessionId="sess-p4"
        record={BASE_RECORD}
        visible={true}
        sessionRunning={false}
        onMinimize={vi.fn()}
        onClose={vi.fn()}
      />
    );

    const iframe = screen.getByTestId('session-recipe-overlay-iframe') as HTMLIFrameElement;
    const doc = document.implementation.createHTMLDocument('recipe');
    const btn = doc.createElement('button');
    btn.id = 'target-btn';
    const clickSpy = vi.fn();
    btn.addEventListener('click', clickSpy);
    doc.body.appendChild(btn);
    Object.defineProperty(iframe, 'contentDocument', { value: doc, configurable: true });

    // 下发动作批：滑入 + 点击 + 聚光灯标注 + 长等待步骤（供测试双击 Esc 急停）
    act(() => {
      for (const fn of wsHandlers.get(MessageType.RECIPE_UI_ACTION) ?? []) {
        fn({
          type: MessageType.RECIPE_UI_ACTION,
          timestamp: new Date().toISOString(),
          data: {
            recipe: 'frago_text_studio',
            slot: 'default',
            session_id: 'sess-p4',
            batch_id: 'b-1',
            actions: [
              { op: 'click', selector: '#target-btn', delayMs: 5 },
              { op: 'overlay', selector: '#target-btn', label: '正在操作', delayMs: 5000 },
            ],
          },
        });
      }
    });

    await waitFor(() => {
      expect(clickSpy).toHaveBeenCalledTimes(1);
      expect(screen.getByTestId('ro-vp-vcursor')).toBeInTheDocument();
      expect(screen.getByTestId('ro-vp-spotlight-label')).toHaveTextContent('正在操作');
    });

    // 双击 Esc 亚秒急停（<100ms）：立刻清光标、撤聚光灯并显示急停提示
    const t0 = performance.now();
    fireEvent.keyDown(window, { key: 'Escape' });
    fireEvent.keyDown(window, { key: 'Escape' });
    const elapsed = performance.now() - t0;

    expect(elapsed).toBeLessThan(100);
    await waitFor(() => {
      expect(screen.queryByTestId('ro-vp-vcursor')).not.toBeInTheDocument();
      expect(screen.queryByTestId('ro-vp-spotlight-box')).not.toBeInTheDocument();
    });
  });

  it('动作批取消检查点在 abort 后立即中断剩余步骤', async () => {
    const controller = new AbortController();
    const setCursor = vi.fn();
    const setSpotlight = vi.fn();
    const promise = executeRecipeDomActionBatch(
      null,
      [
        { op: 'cursor', x: 50, y: 60, delayMs: 2000 },
        { op: 'click', x: 100, y: 100, delayMs: 10 },
      ],
      controller.signal,
      { setCursor, setSpotlight }
    );
    controller.abort();
    const res = await promise;
    expect(res.aborted).toBe(true);
    expect(res.completedSteps).toBe(0);
  });

  it('会话解耦语音控制器复用 transcribe(auto_send=false)、过滤回声，并把指令发往当前会话', async () => {
    const onTranscript = vi.fn();
    const fetchMock = vi.fn(async (_url: RequestInfo | URL, init?: RequestInit) => {
      const body = JSON.parse(String(init?.body ?? '{}'));
      expect(body.auto_send).toBe(false);
      expect(body.session_id).toBe('sess-p4');
      return new Response(JSON.stringify({ text: '把第二段标题加粗', dispatched: false }), {
        status: 200,
      });
    });
    vi.stubGlobal('fetch', fetchMock);

    const { result } = renderHook(() =>
      useVoiceCommandController({
        active: true,
        sessionId: 'sess-p4',
        onTranscript,
      })
    );

    // 8 秒回声窗口过滤验证
    expect(isLikelyEcho('正在为您整理文章', [{ norm: '正在为您整理文章', at: Date.now() }])).toBe(true);
    expect(isLikelyEcho('把第二段标题加粗', [{ norm: '正在为您整理文章', at: Date.now() }])).toBe(false);

    await act(async () => {
      const text = await result.current.transcribeAudioBase64('ZmFrZQ==');
      expect(text).toBe('把第二段标题加粗');
    });
    expect(onTranscript).toHaveBeenCalledWith('把第二段标题加粗');
  });

  it('点「转入完整虚拟桌面」按钮透传配方名与槽位，并经 pageStore 交接 URL', () => {
    const onUpgrade = vi.fn((name: string, slot: string) => {
      usePageStore.getState().setPendingDesktopUrl(`http://127.0.0.1:8093/app/${name}/?key=${slot}`);
      usePageStore.getState().switchPage('desktop');
    });

    render(
      <SessionRecipeOverlay
        boundSessionId="sess-p4"
        record={BASE_RECORD}
        visible={true}
        sessionRunning={false}
        onMinimize={vi.fn()}
        onClose={vi.fn()}
        onUpgradeToDesktop={onUpgrade}
      />
    );

    fireEvent.click(screen.getByTestId('session-recipe-overlay-desktop-btn'));
    expect(onUpgrade).toHaveBeenCalledWith('frago_text_studio', 'default');
    expect(usePageStore.getState().currentPage).toBe('desktop');
    expect(usePageStore.getState().consumePendingDesktopUrl()).toBe(
      'http://127.0.0.1:8093/app/frago_text_studio/?key=default'
    );
    expect(usePageStore.getState().pendingDesktopUrl).toBeNull();
  });

  it('语音发出的指令经 L2 sendSessionMessage 绑定到当前会话，绝不发往 desktop-operator', async () => {
    const sendSpy = vi.spyOn(sessionCommands, 'sendSessionMessage').mockResolvedValue({
      clientIntentId: 'out-voice-1',
      outcome: 'settled',
    });

    // 模拟浏览器 SpeechRecognition 触发最终转写
    let capturedRec: { onresult: ((ev: unknown) => void) | null } | null = null;
    class FakeSpeechRecognition {
      lang = '';
      continuous = false;
      interimResults = false;
      onresult: ((ev: unknown) => void) | null = null;
      onerror: (() => void) | null = null;
      onend: (() => void) | null = null;
      start() {
        capturedRec = this;
      }
      stop() {}
      abort() {}
    }
    vi.stubGlobal('SpeechRecognition', FakeSpeechRecognition);
    vi.stubGlobal('fetch', vi.fn(async () => new Response('{}', { status: 200 })));

    render(
      <SessionRecipeOverlay
        boundSessionId="sess-p4"
        record={BASE_RECORD}
        visible={true}
        sessionRunning={false}
        onMinimize={vi.fn()}
        onClose={vi.fn()}
      />
    );

    fireEvent.click(screen.getByTestId('session-recipe-overlay-mic-btn'));
    expect(screen.getByTestId('session-recipe-overlay-voice-bar')).toBeInTheDocument();

    await act(async () => {
      capturedRec?.onresult?.({
        results: [Object.assign([{ transcript: '把开头改简短一点' }], { isFinal: true })],
      });
    });

    await waitFor(() => {
      expect(sendSpy).toHaveBeenCalledTimes(1);
    });
    expect(sendSpy.mock.calls[0][0].sessionId).toBe('sess-p4');
    expect(sendSpy.mock.calls[0][0].source).toBe('recipe_overlay');
    expect(sendSpy.mock.calls[0][0].text).toContain('把开头改简短一点');
  });
});
