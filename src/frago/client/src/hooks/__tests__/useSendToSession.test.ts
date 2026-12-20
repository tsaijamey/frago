/**
 * 递话之后页面摆哪一档。
 *
 * 盯的是 CoreAgent 那种形态：那一场正忙，这句话只在助手两次模型调用的空档被读到，
 * **递进去不等于被接住**。服务端为此当场回 ``status: "queued"``（那条路不等整轮），
 * 页面收到就得当场把信封换成「排队中」——一路显示「已发送」会让人以为话已经进去了。
 */
import { act, renderHook } from '@testing-library/react';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';

import i18n from '@/i18n';
import { resetInFlightRegistry } from '@/commands/inFlightRegistry';
import { resetSessionSyncEngine } from '@/services/sessionSyncEngine';
import { useSessionLedgerStore } from '@/stores/sessionLedgerStore';
import { useSendToSession } from '../useSendToSession';

beforeAll(async () => {
  await i18n.changeLanguage('zh');
});

beforeEach(() => {
  useSessionLedgerStore.getState().reset();
  resetInFlightRegistry();
  resetSessionSyncEngine();
});

afterEach(() => {
  useSessionLedgerStore.getState().reset();
  resetInFlightRegistry();
  resetSessionSyncEngine();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

const SID = 'core_18dbe0cfd02cb8a00000865f0000';

function stubSend(status: string) {
  return vi.fn(
    async () =>
      ({
        ok: true,
        json: async () => ({ sid: SID, status, text: '' }),
      }) as Response
  );
}

describe('递话之后的排队口', () => {
  it('服务端说排队，就当场把信封编号交回去让页面标成排队中', async () => {
    vi.stubGlobal('fetch', stubSend('queued'));
    const marked: (string | undefined)[] = [];
    const { result } = renderHook(() =>
      useSendToSession(SID, { onSendStart: () => 'out-1', onQueued: (id) => marked.push(id) })
    );

    act(() => result.current.setText('接着干'));
    await act(async () => {
      await result.current.send();
    });

    expect(marked).toEqual(['out-1']);
  });

  it('照常等整轮的那一条不喊排队：它回来时那句话早进了会话', async () => {
    vi.stubGlobal('fetch', stubSend('activating'));
    const marked: unknown[] = [];
    const { result } = renderHook(() =>
      useSendToSession(SID, { onSendStart: () => 'out-2', onQueued: (id) => marked.push(id) })
    );

    act(() => result.current.setText('接着干'));
    await act(async () => {
      await result.current.send();
    });

    expect(marked).toEqual([]);
  });

  it('没发出去的那一单不喊排队——它压根没进去，并按 R3-C5 结构化错误码映射提示', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(
        async () =>
          ({
            ok: false,
            status: 409,
            json: async () => ({
              detail: '这一场还在跑',
              block_reason: 'running',
              error_kind: 'busy',
            }),
          }) as Response
      )
    );
    const marked: unknown[] = [];
    const { result } = renderHook(() =>
      useSendToSession(SID, { onSendStart: () => 'out-3', onQueued: (id) => marked.push(id) })
    );

    act(() => result.current.setText('接着干'));
    await act(async () => {
      await result.current.send();
    });

    expect(marked).toEqual([]);
    expect(result.current.error).toBe(
      '会话终端正在处理上一条内容，已保留输入，可稍后重试或改用排队发送'
    );
  });

  it('若请求在途期间记录流已证实该话入库（deliveredAt 到达），即使迟到 503 返回也严格遵守终态不可逆、不亮误报红条与不退回原文', async () => {
    let settleFetch: ((res: Response) => void) | null = null;
    vi.stubGlobal(
      'fetch',
      vi.fn(
        () =>
          new Promise<Response>((resolve) => {
            settleFetch = resolve;
          })
      )
    );
    const { result, rerender } = renderHook(
      ({ deliveredAt }: { deliveredAt: number | null }) =>
        useSendToSession(SID, { deliveredAt }),
      { initialProps: { deliveredAt: null as number | null } }
    );

    act(() => result.current.setText('已经落盘的话'));
    let sendPromise!: Promise<void>;
    act(() => {
      sendPromise = result.current.send();
    });

    // 在途期间记录流送达，意图进入终态 settled
    rerender({ deliveredAt: Date.now() });

    await act(async () => {
      settleFetch?.({
        ok: false,
        status: 503,
        json: async () => ({ detail: 'LLM call 1 failed' }),
      } as Response);
      await sendPromise;
    });

    expect(result.current.error).toBeNull();
    expect(result.current.text).toBe('');
  });

  it('409 submit_unconfirmed 返回结构化错误文案并保留草稿，不设置阻断码', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(
        async () =>
          ({
            ok: false,
            status: 409,
            json: async () => ({
              detail: '投喂未确认进入对话记录',
              block_reason: null,
              error_kind: 'submit_unconfirmed',
            }),
          }) as Response
      )
    );
    const { result } = renderHook(() => useSendToSession(SID));

    act(() => result.current.setText('需核对终端的话'));
    await act(async () => {
      await result.current.send();
    });

    expect(result.current.error).toBe(
      '内容已送至终端但未确认进入对话记录，已保留输入；请确认终端状态后再试'
    );
    expect(result.current.serverBlockReason).toBeNull();
    expect(result.current.text).toBe('需核对终端的话');
  });

  it('收到 status=queued 时立即停止发送中状态并透出 serverBlockReason', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => ({
        ok: true,
        json: async () => ({
          sid: SID,
          status: 'queued',
          text: '',
          block_reason: 'running',
        }),
      }) as Response)
    );
    let resolveOnSent: () => void = () => {};
    const onSent = vi.fn(
      () =>
        new Promise<void>((resolve) => {
          resolveOnSent = resolve;
        })
    );
    const { result } = renderHook(() => useSendToSession(SID, { onSent }));

    act(() => result.current.setText('后台排队消息'));
    let sendPromise!: Promise<void>;
    act(() => {
      sendPromise = result.current.send();
    });
    expect(result.current.sending).toBe(true);

    // fetch 返回 queued 后，即便 onSent 尚未 resolve，sending 也已归位
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(result.current.sending).toBe(false);
    expect(result.current.serverBlockReason).toBe('running');

    await act(async () => {
      resolveOnSent();
      await sendPromise;
    });
  });

  it('interruptSend 调用 /interrupt-send 并在 409 失败时按结构化错误码退回草稿与受控提示', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => ({
        ok: false,
        status: 409,
        json: async () => ({
          detail: '该终端由外部窗口托管，无法从此界面直接中止',
          block_reason: 'submit_view_drifted',
          error_kind: 'view_drifted',
        }),
      }) as Response)
    );
    const { result } = renderHook(() => useSendToSession(SID));
    act(() => result.current.setText('打断并重发'));
    let ok = true;
    await act(async () => {
      ok = await result.current.interruptSend();
    });
    expect(ok).toBe(false);
    expect(result.current.text).toBe('打断并重发');
    expect(result.current.serverBlockReason).toBe('submit_view_drifted');
    expect(result.current.error).toBe(
      '终端画面已切离原对话，已拦截发送以免串号并保留输入；请切回原对话或重开终端后再试'
    );
  });
});
