/**
 * 阶段 3 门禁单测：无固定输入框瞬时圆胶囊复用、非编辑态 ⌘V 贴图、编辑态放行、
 * 划词冻结快照、L2 统一发送与失败无损回弹、截图不入账本、脏态保护安全刷新与 4 秒轻提示。
 */

import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import * as sessionCommands from '@/commands/sessionCommands';
import { getSessionSyncEngine, resetSessionSyncEngine } from '@/services/sessionSyncEngine';
import { getWebSocketClient, MessageType, type WebSocketMessage } from '@/api/websocket';
import { useSessionLedgerStore } from '@/stores/sessionLedgerStore';
import {
  buildRecipeOverlayPrompt,
  isEditableElement,
  isIframeDirty,
  RECIPE_OVERLAY_FIRST_TIP_KEY,
} from '@/utils/recipeOverlayBridge';
import SessionRecipeOverlay, { type SessionRecipeOverlayRecord } from '../SessionRecipeOverlay';

const BASE_RECORD: SessionRecipeOverlayRecord = {
  sessionId: 'sess-overlay-3',
  recipeName: 'frago_text_studio',
  recipeTitle: '文本工作台',
  slot: 'default',
  minimized: false,
  openedAt: 1_700_000_000_000,
};

describe('阶段 3 · 无固定输入框瞬时问答、贴图、选文、脏态保护与轻提示', () => {
  let wsHandlers: Map<string, Array<(msg: WebSocketMessage) => void>>;

  beforeEach(() => {
    window.localStorage.removeItem(RECIPE_OVERLAY_FIRST_TIP_KEY);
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
    vi.useRealTimers();
    vi.restoreAllMocks();
  });

  it('常态零固定输入框，首次打开浮出 4 秒轻提示并写入 localStorage 已读', () => {
    vi.useFakeTimers();
    render(
      <SessionRecipeOverlay
        boundSessionId="sess-overlay-3"
        record={BASE_RECORD}
        visible={true}
        sessionRunning={false}
        onMinimize={vi.fn()}
        onClose={vi.fn()}
      />
    );

    expect(screen.queryByTestId('ro-float-composer-wrap')).not.toBeInTheDocument();
    expect(screen.getByTestId('session-recipe-overlay-first-tip')).toBeInTheDocument();
    expect(window.localStorage.getItem(RECIPE_OVERLAY_FIRST_TIP_KEY)).toBe('1');

    act(() => {
      vi.advanceTimersByTime(4100);
    });
    expect(screen.queryByTestId('session-recipe-overlay-first-tip')).not.toBeInTheDocument();
  });

  it('⌘J 唤起真复用 PromptComposerBox 圆胶囊；Esc 仅收起输入盒且不收起浮层', () => {
    window.localStorage.setItem(RECIPE_OVERLAY_FIRST_TIP_KEY, '1');
    const onMinimize = vi.fn();
    render(
      <SessionRecipeOverlay
        boundSessionId="sess-overlay-3"
        record={BASE_RECORD}
        visible={true}
        sessionRunning={false}
        onMinimize={onMinimize}
        onClose={vi.fn()}
      />
    );

    fireEvent.keyDown(window, { key: 'j', metaKey: true });
    const shell = screen.getByTestId('ro-ask-shell');
    expect(shell).toHaveAttribute('data-variant', 'compact');
    expect(shell).toHaveAttribute('data-expanded', 'no');
    // 06b 返修铁律：严禁另画独立弹窗顶栏与底栏杂项
    expect(screen.queryByTestId('ro-ask-hd')).not.toBeInTheDocument();

    // Esc 优先只关输入盒，浮层本身保持打开
    fireEvent.keyDown(window, { key: 'Escape' });
    expect(screen.queryByTestId('ro-float-composer-wrap')).not.toBeInTheDocument();
    expect(onMinimize).not.toHaveBeenCalled();

    // 再按一次 Esc 才执行保活收起浮层
    fireEvent.keyDown(window, { key: 'Escape' });
    expect(onMinimize).toHaveBeenCalledWith('sess-overlay-3');
  });

  it('非编辑态粘贴图片自动唤起圆胶囊 + 上方独立托盘；编辑态放行不劫持', async () => {
    window.localStorage.setItem(RECIPE_OVERLAY_FIRST_TIP_KEY, '1');
    render(
      <SessionRecipeOverlay
        boundSessionId="sess-overlay-3"
        record={BASE_RECORD}
        visible={true}
        sessionRunning={false}
        onMinimize={vi.fn()}
        onClose={vi.fn()}
      />
    );

    const imgFile = new File(['fake-png'], 'shot.png', { type: 'image/png' });
    const pasteEvent = new Event('paste', { bubbles: true, cancelable: true }) as ClipboardEvent;
    Object.defineProperty(pasteEvent, 'clipboardData', {
      value: { files: [imgFile], items: [] },
    });

    // 非编辑态在窗口粘贴截图：立即拦截并唤起圆胶囊 + 上方独立托盘
    await act(async () => {
      window.dispatchEvent(pasteEvent);
    });

    await waitFor(() => {
      expect(screen.getByTestId('ro-float-composer-wrap')).toBeInTheDocument();
      expect(screen.getByTestId('ro-float-tray')).toBeInTheDocument();
      expect(screen.getByTestId('ro-float-image-card')).toBeInTheDocument();
    });
    // 独立托盘必须在 PromptComposerBox 圆胶囊外部正上方，绝不塞进胶囊内部
    const tray = screen.getByTestId('ro-float-tray');
    const pillShell = screen.getByTestId('ro-ask-shell');
    expect(pillShell.contains(tray)).toBe(false);
    expect(screen.getByTestId('ro-float-src-tag')).toHaveTextContent('frago_text_studio');

    // 验证 isEditableElement 对 contenteditable / textarea 返回 true，确保编辑态放行
    const editableDiv = document.createElement('div');
    editableDiv.setAttribute('contenteditable', 'true');
    expect(isEditableElement(editableDiv)).toBe(true);
    expect(isEditableElement(document.createElement('textarea'))).toBe(true);
    expect(isEditableElement(document.createElement('div'))).toBe(false);
  });

  it('经 L2 统一发送（source=recipe_overlay）发完即隐输入盒；失败时内存无损回弹草稿', async () => {
    window.localStorage.setItem(RECIPE_OVERLAY_FIRST_TIP_KEY, '1');
    const sendSpy = vi.spyOn(sessionCommands, 'sendSessionMessage');

    // 第一次模拟失败：验证无损回弹草稿并重现输入盒
    sendSpy.mockResolvedValueOnce({
      clientIntentId: 'out-fail-1',
      outcome: 'failed',
      errorCode: 'server_unavailable',
    });

    render(
      <SessionRecipeOverlay
        boundSessionId="sess-overlay-3"
        record={BASE_RECORD}
        visible={true}
        sessionRunning={false}
        onMinimize={vi.fn()}
        onClose={vi.fn()}
      />
    );

    fireEvent.click(screen.getByTestId('session-recipe-overlay-ask-btn'));
    const input = screen.getByTestId('ro-ask-input') as HTMLTextAreaElement;
    fireEvent.change(input, { target: { value: '请把第三段改精炼' } });
    fireEvent.click(screen.getByTestId('ro-ask-send'));

    await waitFor(() => {
      expect(sendSpy).toHaveBeenCalledTimes(1);
      expect(screen.getByTestId('ro-ask-input')).toHaveValue('请把第三段改精炼');
    });
    expect(sendSpy.mock.calls[0][0].sessionId).toBe('sess-overlay-3');
    expect(sendSpy.mock.calls[0][0].source).toBe('recipe_overlay');
    expect(sendSpy.mock.calls[0][0].text).toContain('recipe=#frago_text_studio');
    expect(sendSpy.mock.calls[0][0].text).toContain('先读取配方最新状态');

    // 第二次模拟成功：发完立刻隐去输入盒、浮层保持打开
    sendSpy.mockResolvedValueOnce({
      clientIntentId: 'out-ok-2',
      outcome: 'settled',
    });
    fireEvent.click(screen.getByTestId('ro-ask-send'));

    await waitFor(() => {
      expect(sendSpy).toHaveBeenCalledTimes(2);
      expect(screen.queryByTestId('ro-float-composer-wrap')).not.toBeInTheDocument();
    });
    expect(screen.getByTestId('session-recipe-overlay-sess-overlay-3')).toBeInTheDocument();
  });

  it('RECIPE_STATE_CHANGED：脏态探测阻止强刷并展示非阻塞刷新条；buildRecipeOverlayPrompt 组装准确', () => {
    window.localStorage.setItem(RECIPE_OVERLAY_FIRST_TIP_KEY, '1');
    const engine = getSessionSyncEngine();
    engine.start();

    render(
      <SessionRecipeOverlay
        boundSessionId="sess-overlay-3"
        record={BASE_RECORD}
        visible={true}
        sessionRunning={false}
        onMinimize={vi.fn()}
        onClose={vi.fn()}
      />
    );

    const iframe = screen.getByTestId('session-recipe-overlay-iframe') as HTMLIFrameElement;
    // 在 jsdom 下注入标准同源 HTML 文档与聚焦的 textarea 模拟用户正在改字
    const doc = document.implementation.createHTMLDocument('recipe');
    const editor = doc.createElement('textarea');
    doc.body.appendChild(editor);
    Object.defineProperty(doc, 'activeElement', { value: editor, configurable: true });
    Object.defineProperty(iframe, 'contentDocument', { value: doc, configurable: true });
    fireEvent.load(iframe);
    expect(isIframeDirty(doc, 0)).toBe(true);

    // 推送配方变更事件：因处于编辑脏态，严禁强刷，顶栏必须出现非阻塞刷新条
    act(() => {
      for (const fn of wsHandlers.get(MessageType.RECIPE_STATE_CHANGED) ?? []) {
        fn({
          type: MessageType.RECIPE_STATE_CHANGED,
          timestamp: new Date().toISOString(),
          data: {
            recipe: 'frago_text_studio',
            slot: 'default',
            recipe_rev: 1,
            server_boot_id: 'boot-phase3',
          },
        });
      }
    });

    expect(screen.getByTestId('session-recipe-overlay-dirty-banner')).toBeInTheDocument();

    // 验证纯文本出处头与引用块封装
    const prompt = buildRecipeOverlayPrompt({
      recipeName: 'frago_text_studio',
      slot: 'default',
      resourceId: 'doc-1',
      quotes: ['第三段原文'],
      userText: '帮我润色',
    });
    expect(prompt).toContain('[frago-recipe-overlay recipe=#frago_text_studio | slot=default | resource=doc-1 | quotes=1]');
    expect(prompt).toContain('"""\n第三段原文\n"""');
    expect(prompt).toContain('帮我润色');
  });
});
