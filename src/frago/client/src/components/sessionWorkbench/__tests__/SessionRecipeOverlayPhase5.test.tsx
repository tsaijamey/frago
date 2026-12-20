/**
 * 阶段 5 门禁单测：frago-recipe-bridge v1 双向握手、上下文锚点注入、
 * 协议级无闪烁 postMessage 热更新（零 iframe 重载）与存量老配方平滑回退。
 */

import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import * as sessionCommands from '@/commands/sessionCommands';
import { getWebSocketClient, MessageType, type WebSocketMessage } from '@/api/websocket';
import { getSessionSyncEngine, resetSessionSyncEngine } from '@/services/sessionSyncEngine';
import { useSessionLedgerStore } from '@/stores/sessionLedgerStore';
import {
  RECIPE_BRIDGE_PROTOCOL,
  RECIPE_BRIDGE_VERSION,
  RECIPE_OVERLAY_FIRST_TIP_KEY,
} from '@/utils/recipeOverlayBridge';
import SessionRecipeOverlay, { type SessionRecipeOverlayRecord } from '../SessionRecipeOverlay';

const BASE_RECORD: SessionRecipeOverlayRecord = {
  sessionId: 'sess-p5',
  recipeName: 'frago_text_studio',
  recipeTitle: '文本工作台',
  slot: 'default',
  minimized: false,
  openedAt: 1_700_000_000_000,
};

describe('阶段 5 · frago-recipe-bridge v1 双向热更新与对象锚点协议', () => {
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
    vi.restoreAllMocks();
  });

  it('握手 hotReload 后收到 RECIPE_STATE_CHANGED 走 postMessage 增量热更且零重载 iframe，发问携带精准文档与段落锚点', async () => {
    const engine = getSessionSyncEngine();
    engine.start();

    const sendSpy = vi.spyOn(sessionCommands, 'sendSessionMessage').mockResolvedValue({
      clientIntentId: 'out-p5-1',
      outcome: 'settled',
    });

    render(
      <SessionRecipeOverlay
        boundSessionId="sess-p5"
        record={BASE_RECORD}
        visible={true}
        sessionRunning={false}
        onMinimize={vi.fn()}
        onClose={vi.fn()}
      />
    );

    const iframe = screen.getByTestId('session-recipe-overlay-iframe') as HTMLIFrameElement;
    const postMessageSpy = vi.fn();
    const fakeContentWindow = { postMessage: postMessageSpy } as unknown as Window;
    Object.defineProperty(iframe, 'contentWindow', {
      value: fakeContentWindow,
      configurable: true,
    });

    // 1. 标杆配方通过 frago-recipe-bridge v1 发送 ready 与 context 锚点
    act(() => {
      window.dispatchEvent(
        new MessageEvent('message', {
          origin: window.location.origin,
          source: fakeContentWindow,
          data: {
            protocol: RECIPE_BRIDGE_PROTOCOL,
            version: RECIPE_BRIDGE_VERSION,
            type: 'frago:recipe:ready',
            recipe: 'frago_text_studio',
            capabilities: { hotReload: true, contextAnchor: true },
          },
        })
      );
      window.dispatchEvent(
        new MessageEvent('message', {
          origin: window.location.origin,
          source: fakeContentWindow,
          data: {
            protocol: RECIPE_BRIDGE_PROTOCOL,
            version: RECIPE_BRIDGE_VERSION,
            type: 'frago:recipe:context',
            resourceId: '20261217-220000-demo-doc',
            anchorText: '第三段核心结论',
            rev: 2,
            dirty: false,
          },
        })
      );
    });

    // 2. 收到 RECIPE_STATE_CHANGED：必须走 postMessage 增量热更，严禁替换 iframe 实例
    act(() => {
      for (const fn of wsHandlers.get(MessageType.RECIPE_STATE_CHANGED) ?? []) {
        fn({
          type: MessageType.RECIPE_STATE_CHANGED,
          timestamp: new Date().toISOString(),
          data: {
            recipe: 'frago_text_studio',
            slot: 'default',
            recipe_rev: 3,
            server_boot_id: 'boot-p5',
            mode: 'save_content',
            resource_id: '20261217-220000-demo-doc',
          },
        });
      }
    });

    expect(postMessageSpy).toHaveBeenCalledTimes(1);
    expect(postMessageSpy.mock.calls[0][0]).toMatchObject({
      protocol: RECIPE_BRIDGE_PROTOCOL,
      version: RECIPE_BRIDGE_VERSION,
      type: 'frago:host:state-changed',
      recipe: 'frago_text_studio',
      recipeRev: 3,
      resourceId: '20261217-220000-demo-doc',
    });
    // 同一 iframe DOM 节点原位保留，零重建闪烁
    expect(screen.getByTestId('session-recipe-overlay-iframe')).toBe(iframe);

    // 3. 在浮层内发问：自动携带 bridge 上报的 resourceId 与 anchorText
    fireEvent.click(screen.getByTestId('session-recipe-overlay-ask-btn'));
    fireEvent.change(screen.getByTestId('ro-ask-input'), {
      target: { value: '请扩写这一段' },
    });
    fireEvent.click(screen.getByTestId('ro-ask-send'));

    await waitFor(() => {
      expect(sendSpy).toHaveBeenCalledTimes(1);
    });
    const sentText = sendSpy.mock.calls[0][0].text;
    expect(sentText).toContain('resource=20261217-220000-demo-doc');
    expect(sentText).toContain('anchor=第三段核心结论');
  });
});
