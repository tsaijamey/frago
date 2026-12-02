/**
 * 递话之后页面摆哪一档。
 *
 * 盯的是 CoreAgent 那种形态：那一场正忙，这句话只在助手两次模型调用的空档被读到，
 * **递进去不等于被接住**。服务端为此当场回 ``status: "queued"``（那条路不等整轮），
 * 页面收到就得当场把信封换成「排队中」——一路显示「已发送」会让人以为话已经进去了。
 */
import { act, renderHook } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';

import { useSendToSession } from '../useSendToSession';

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

  it('没发出去的那一单不喊排队——它压根没进去', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => ({ ok: false, status: 409, json: async () => ({ detail: '这一场还在跑' }) }) as Response)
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
    expect(result.current.error).toContain('还在跑');
  });

  it('若请求报错退回输入框后记录流证实该话已入库（deliveredAt 到达），立即撤回误报红条与退回的原文', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(
        async () =>
          ({
            ok: false,
            status: 503,
            json: async () => ({ detail: 'LLM call 1 failed' }),
          }) as Response
      )
    );
    const { result, rerender } = renderHook(
      ({ deliveredAt }: { deliveredAt: number | null }) =>
        useSendToSession(SID, { deliveredAt }),
      { initialProps: { deliveredAt: null as number | null } }
    );

    act(() => result.current.setText('已经落盘的话'));
    await act(async () => {
      await result.current.send();
    });

    expect(result.current.error).toContain('LLM call 1 failed');
    expect(result.current.text).toBe('已经落盘的话');

    rerender({ deliveredAt: Date.now() });

    expect(result.current.error).toBeNull();
    expect(result.current.text).toBe('');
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

  it('interruptSend 调用 /interrupt-send 并在失败时完整退回草稿与错误', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => ({
        ok: false,
        status: 409,
        json: async () => ({ detail: '该终端由外部窗口托管，无法从此界面直接中止' }),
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
    expect(result.current.error).toContain('外部窗口托管');
  });
});
