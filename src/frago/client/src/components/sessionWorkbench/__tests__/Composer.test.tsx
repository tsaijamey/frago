/**
 * 输入区的组件测试。
 *
 * 覆盖四条硬要求各自最容易破的那一面：发完要重拉真记录、失败一个字都不许丢、图片粘进来
 * 要能看见也要能逐个撤、三家的会话都发得出去而一场都没选时闸死。
 *
 * 不连真服务端——`fetch` 全程被替身接管，只核对出门的那一份请求长什么样。
 */

import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import type { SendTrail } from '@/hooks/useWorkbenchRecords';
import Composer, { blockReason } from '../Composer';
import i18n from '@/i18n';
import { useSessionLedgerStore } from '@/stores/sessionLedgerStore';
import { resetSessionSyncEngine } from '@/services/sessionSyncEngine';
import { resetInFlightRegistry } from '@/commands/inFlightRegistry';

/**
 * 界面上的字全部走词表了，用例断言的是中文那一份，所以先把语言切到中文。
 *
 * 这一句顺带把另一件事也核了：`zh.json` 里的字必须与从前写死在组件里的逐字相同，
 * 差一个标点，下面这些断言就红。
 */
beforeAll(async () => {
  await i18n.changeLanguage('zh');
});


const SID = '00a02979-7eb4-5c70-94ae-867c8281e3f6';
const OPENCODE_SID = 'ses_058288655ffeYMxYC1AZKCcv56';
const CODEX_SID = '01a01a98-82e9-7013-b24e-e5e91b03995a';

const NOOP = () => {};

/** 发送成功时服务端回什么。 */
function okResponse() {
  return {
    ok: true,
    status: 200,
    json: async () => ({ sid: SID, status: 'warm', text: '' }),
  } as unknown as Response;
}

/** 发送失败时服务端回什么。原因照抄 FastAPI 的 `detail`。 */
function failResponse(detail: string) {
  return {
    ok: false,
    status: 500,
    json: async () => ({ detail }),
  } as unknown as Response;
}

/** 出门那一份请求的 body。 */
function sentBody(fetchMock: ReturnType<typeof vi.fn>, callIndex = 0) {
  return JSON.parse(String(fetchMock.mock.calls[callIndex][1].body)) as {
    text: string;
    images: string[];
    documents: { name: string; data: string }[];
  };
}

function pngFile(name = 'shot.png') {
  return new File(['fake-png-bytes'], name, { type: 'image/png' });
}

/** 一份非图片文件。MIME 不是 image/*，所以它该被分到文档那条路。 */
function docFile(name = 'spec.md', type = 'text/markdown') {
  return new File(['# spec'], name, { type });
}

/** 这个控件此刻按不按得动。用原生属性判，不依赖 jest-dom 的匹配器。 */
function isDisabled(testId: string): boolean {
  return (screen.getByTestId(testId) as HTMLButtonElement | HTMLTextAreaElement).disabled;
}

/**
 * 把一张图粘进文本框，等它的缩略图出现。
 *
 * 等的是「总数到了 `expectTotal` 张」，不是「至少有一张」——读文件是异步的，连粘两张时
 * 后一张还没读完，「至少有一张」早就成立了，等于没等。
 */
async function pasteImage(name?: string, expectTotal = 1) {
  fireEvent.paste(screen.getByTestId('composer-input'), {
    clipboardData: { files: [pngFile(name)] },
  });
  await waitFor(() =>
    expect(screen.getAllByTestId('composer-thumb')).toHaveLength(expectTotal)
  );
}

let fetchMock: ReturnType<typeof vi.fn>;

beforeEach(() => {
  useSessionLedgerStore.getState().reset();
  resetInFlightRegistry();
  resetSessionSyncEngine();
  fetchMock = vi.fn(async () => okResponse());
  vi.stubGlobal('fetch', fetchMock);
});

afterEach(() => {
  useSessionLedgerStore.getState().reset();
  resetInFlightRegistry();
  resetSessionSyncEngine();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe('blockReason 可发判定', () => {
  it('只有一场都没选才闸死，三家的会话都发得出去', () => {
    // 交回的是词表键，取字由界面做——这样切语言时这句提示才跟着变。
    expect(blockReason(null)).toBe('workbench.composer.blockedNoSession');
    expect(blockReason(SID)).toBeNull();
    expect(blockReason(OPENCODE_SID)).toBeNull();
    expect(blockReason(CODEX_SID)).toBeNull();
  });
});

describe('Composer 输入区', () => {
  it('纯文本发出去，发完重拉真记录', async () => {
    const onSent = vi.fn();
    render(<Composer sessionId={SID} family="claude-code" onSent={onSent} />);

    fireEvent.change(screen.getByTestId('composer-input'), { target: { value: '  开工  ' } });
    fireEvent.click(screen.getByTestId('composer-send'));

    await waitFor(() => expect(onSent).toHaveBeenCalledTimes(1));
    expect(fetchMock.mock.calls[0][0]).toContain(`/api/workbench/sessions/${SID}/send`);
    expect(sentBody(fetchMock)).toEqual({ text: '开工', images: [], documents: [], skills: [] });
    // 成功才清空。
    expect((screen.getByTestId('composer-input') as HTMLTextAreaElement).value).toBe('');
  });

  it('一个字都不打、只挂一张图也能发', async () => {
    const onSent = vi.fn();
    render(<Composer sessionId={SID} family="claude-code" onSent={onSent} />);

    await pasteImage();
    fireEvent.click(screen.getByTestId('composer-send'));

    await waitFor(() => expect(onSent).toHaveBeenCalledTimes(1));
    const body = sentBody(fetchMock);
    expect(body.text).toBe('');
    expect(body.images).toHaveLength(1);
    expect(body.images[0]).toMatch(/^data:image\/png;base64,/);
  });

  it('挂一份文档也能发，它跟图片分两路走', async () => {
    const onSent = vi.fn();
    render(<Composer sessionId={SID} family="claude-code" onSent={onSent} />);

    fireEvent.change(screen.getByTestId('composer-file'), {
      target: { files: [docFile('spec.md')] },
    });
    // 文档不做缩略图，界面上是一行带文件名的条。
    await waitFor(() => expect(screen.getByTestId('composer-doc')).toBeTruthy());
    expect(screen.getByTestId('composer-doc').textContent).toContain('spec.md');
    expect(screen.queryByTestId('composer-thumb')).toBeNull();

    fireEvent.click(screen.getByTestId('composer-send'));
    await waitFor(() => expect(onSent).toHaveBeenCalledTimes(1));

    const body = sentBody(fetchMock);
    expect(body.images).toHaveLength(0);
    expect(body.documents).toHaveLength(1);
    // 原文件名要带上去：服务端拿它给落盘文件起名，agent 靠扩展名判断怎么读。
    expect(body.documents[0].name).toBe('spec.md');
    expect(body.documents[0].data).toMatch(/^data:text\/markdown;base64,/);
  });

  it('同一次选中图片和文档，各归各路', async () => {
    render(<Composer sessionId={SID} family="claude-code" onSent={NOOP} />);

    fireEvent.change(screen.getByTestId('composer-file'), {
      target: { files: [pngFile('shot.png'), docFile('notes.txt', 'text/plain')] },
    });

    await waitFor(() => expect(screen.getByTestId('composer-thumb')).toBeTruthy());
    await waitFor(() => expect(screen.getByTestId('composer-doc')).toBeTruthy());
    expect(screen.getByTestId('composer-doc').textContent).toContain('notes.txt');
  });

  it('文本与附件都空时按钮闸死，请求根本不出门', () => {
    render(<Composer sessionId={SID} family="claude-code" onSent={NOOP} />);

    expect(isDisabled('composer-send')).toBe(true);
    fireEvent.click(screen.getByTestId('composer-send'));
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it('发送失败：输入框还空着，就把这一单原样退回去，说明原因并给重试', async () => {
    fetchMock.mockImplementationOnce(async () => failResponse('send failed: tmux 会话没起来'));
    render(<Composer sessionId={SID} family="claude-code" onSent={NOOP} />);

    fireEvent.change(screen.getByTestId('composer-input'), { target: { value: '这段话不许丢' } });
    await pasteImage();
    fireEvent.click(screen.getByTestId('composer-send'));

    await waitFor(() => expect(screen.getByTestId('composer-error')).toBeTruthy());
    // R3-C5：报错条走结构化错误码映射的大白话，不暴露底层原始异常细节或 HTTP 状态码
    expect(screen.getByTestId('composer-error').textContent).toContain('没发出去');
    expect(screen.getByTestId('composer-error').textContent).not.toMatch(/HTTP\s*\d+/i);
    // 报错条交代原文去哪了：退回了下面的输入框
    expect(screen.getByTestId('composer-kept').textContent).toContain('退回下面的输入框');
    expect((screen.getByTestId('composer-input') as HTMLTextAreaElement).value).toBe('这段话不许丢');
    expect(screen.getAllByTestId('composer-thumb')).toHaveLength(1);

    // 重试就是再调一次，内容还是原来那一份。
    fireEvent.click(screen.getByTestId('composer-retry'));
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2));
    expect(JSON.parse(String(fetchMock.mock.calls[1][1].body)).text).toBe('这段话不许丢');
  });

  it('opencode 的会话照样发得出去，走的是同一条通道', async () => {
    const onSent = vi.fn();
    render(<Composer sessionId={OPENCODE_SID} family="opencode" onSent={onSent} />);

    expect(screen.queryByTestId('composer-blocked')).toBeNull();
    expect(isDisabled('composer-input')).toBe(false);

    fireEvent.change(screen.getByTestId('composer-input'), { target: { value: '接着干' } });
    fireEvent.click(screen.getByTestId('composer-send'));

    await waitFor(() => expect(onSent).toHaveBeenCalledTimes(1));
    // 编号原样进 URL：该续接哪一家由服务端按编号判，前端一个字都不猜。
    expect(fetchMock.mock.calls[0][0]).toContain(
      `/api/workbench/sessions/${encodeURIComponent(OPENCODE_SID)}/send`
    );
  });

  it('codex 的会话一样，来源不再是闸门', async () => {
    const onSent = vi.fn();
    render(<Composer sessionId={CODEX_SID} family="codex" onSent={onSent} />);

    fireEvent.change(screen.getByTestId('composer-input'), { target: { value: '继续' } });
    fireEvent.click(screen.getByTestId('composer-send'));

    await waitFor(() => expect(onSent).toHaveBeenCalledTimes(1));
    expect(fetchMock.mock.calls[0][0]).toContain(`/api/workbench/sessions/${CODEX_SID}/send`);
  });

  it('输入框的占位话写明这一场是哪一家，且文本字号为 16px 与内容区一致', () => {
    render(<Composer sessionId={CODEX_SID} family="codex" onSent={NOOP} />);

    const input = screen.getByTestId('composer-input') as HTMLTextAreaElement;
    expect(input.placeholder).toContain('codex');
    expect(input.className).toContain('text-[16px]');
  });

  it('一场会话都没选时同样闸死，理由是让人先挑一场', () => {
    render(<Composer sessionId={null} family={null} onSent={NOOP} />);

    expect(screen.getByTestId('composer-blocked').textContent).toContain('挑一项任务');
    expect(isDisabled('composer-send')).toBe(true);
  });

  it('粘贴图片出现缩略图，截图不会变成一串乱码落进文本框', async () => {
    render(<Composer sessionId={SID} family="claude-code" onSent={NOOP} />);

    await pasteImage('screenshot.png');
    const thumb = screen.getByTestId('composer-thumb').querySelector('img');
    expect(thumb?.getAttribute('alt')).toBe('screenshot.png');
    expect(thumb?.getAttribute('src')).toMatch(/^data:image\/png;base64,/);
    expect((screen.getByTestId('composer-input') as HTMLTextAreaElement).value).toBe('');
    // 光挂着图，发送按钮就已经能按。
    expect(isDisabled('composer-send')).toBe(false);
  });

  it('拖进来的图片一样收', async () => {
    render(<Composer sessionId={SID} family="claude-code" onSent={NOOP} />);

    fireEvent.drop(screen.getByTestId('composer'), {
      dataTransfer: { files: [pngFile('dropped.png')] },
    });
    await waitFor(() => expect(screen.getAllByTestId('composer-thumb')).toHaveLength(1));
  });

  it('缩略图逐个可移除，移完按钮重新闸死', async () => {
    render(<Composer sessionId={SID} family="claude-code" onSent={NOOP} />);

    await pasteImage('a.png');
    await pasteImage('b.png', 2);

    fireEvent.click(screen.getByLabelText('移除 a.png'));
    await waitFor(() => expect(screen.getAllByTestId('composer-thumb')).toHaveLength(1));
    expect(screen.getByTestId('composer-thumb').querySelector('img')?.getAttribute('alt')).toBe(
      'b.png'
    );

    fireEvent.click(screen.getByLabelText('移除 b.png'));
    await waitFor(() => expect(screen.queryByTestId('composer-thumb')).toBeNull());
    expect(isDisabled('composer-send')).toBe(true);
  });
});

describe('点了发送，输入框当场空出来', () => {
  /** 一条永远不回来的发送请求：模拟"接口要等整整一轮才返回"。 */
  function stubHangingSend() {
    vi.stubGlobal(
      'fetch',
      vi.fn(() => new Promise<Response>(() => {}))
    );
  }

  it('请求还挂着，输入框就已经空了——那句话撤不回，留在框里只会像没发出去', async () => {
    stubHangingSend();
    render(<Composer sessionId={SID} family="claude-code" onSent={() => {}} deliveredAt={null} />);
    const input = screen.getByTestId('composer-input') as HTMLTextAreaElement;
    fireEvent.change(input, { target: { value: '复制到 recipes 目录下' } });
    fireEvent.click(screen.getByTestId('composer-send'));

    await waitFor(() => expect(input.value).toBe(''));
    expect(screen.getByTestId('composer-send').textContent).toContain('发送中');
  });

  it('送达信号到就把按钮放回去，不必等整轮跑完', async () => {
    stubHangingSend();
    const { rerender } = render(
      <Composer sessionId={SID} family="claude-code" onSent={() => {}} deliveredAt={null} />
    );
    fireEvent.change(screen.getByTestId('composer-input'), { target: { value: '接着说' } });
    fireEvent.click(screen.getByTestId('composer-send'));
    await waitFor(() => expect(screen.getByTestId('composer-send').textContent).toContain('发送中'));

    rerender(
      <Composer sessionId={SID} family="claude-code" onSent={() => {}} deliveredAt={Date.now()} />
    );
    await waitFor(() =>
      expect(screen.getByTestId('composer-send').textContent).not.toContain('发送中')
    );
  });

  it('出门那一刻就报出原文与附件数，好给它开一个信封', async () => {
    stubHangingSend();
    const onSendStart = vi.fn(() => 'out-1');
    render(
      <Composer
        sessionId={SID}
        family="claude-code"
        onSent={() => {}}
        onSendStart={onSendStart}
      />
    );
    fireEvent.change(screen.getByTestId('composer-input'), { target: { value: '把日志翻出来' } });
    await pasteImage();
    fireEvent.click(screen.getByTestId('composer-send'));

    await waitFor(() => expect(onSendStart).toHaveBeenCalledWith('把日志翻出来', 1));
  });

  it('放行之后人接着打的新内容，不许被上一单的返回抹掉', async () => {
    // 上一单最终会回来，那时它若再清一次，人刚打的下一句就凭空消失了。
    let settle: ((r: Response) => void) | null = null;
    vi.stubGlobal(
      'fetch',
      vi.fn(() => new Promise<Response>((res) => { settle = res; }))
    );
    const { rerender } = render(
      <Composer sessionId={SID} family="claude-code" onSent={() => {}} deliveredAt={null} />
    );
    const input = screen.getByTestId('composer-input') as HTMLTextAreaElement;
    fireEvent.change(input, { target: { value: '第一句' } });
    fireEvent.click(screen.getByTestId('composer-send'));
    await waitFor(() => expect(input.value).toBe(''));

    rerender(
      <Composer sessionId={SID} family="claude-code" onSent={() => {}} deliveredAt={Date.now()} />
    );

    fireEvent.change(input, { target: { value: '第二句还没发' } });
    await act(async () => {
      settle?.({ ok: true, json: async () => ({ sid: SID, status: 'ready', text: '' }) } as Response);
      await Promise.resolve();
    });
    expect(input.value).toBe('第二句还没发');
  });
});

describe('服务器重启，等整轮的那条请求断在半路', () => {
  /** 请求先挂着，由用例决定什么时候让它断：跟服务器重启时浏览器看到的一样，是连接失败。 */
  function stubDroppableSend() {
    let drop: (() => void) | null = null;
    vi.stubGlobal(
      'fetch',
      vi.fn(
        () =>
          new Promise<Response>((_, reject) => {
            drop = () => reject(new TypeError('Failed to fetch'));
          })
      )
    );
    return async () => {
      await act(async () => {
        drop?.();
        await Promise.resolve();
      });
    };
  }

  it('话已经送达再断：当它发成了，不亮红条，也不退回输入框', async () => {
    const dropConnection = stubDroppableSend();
    const onSendFailed = vi.fn();
    const { rerender } = render(
      <Composer sessionId={SID} family="claude-code" onSent={NOOP} onSendFailed={onSendFailed} deliveredAt={null} />
    );
    const input = screen.getByTestId('composer-input') as HTMLTextAreaElement;
    fireEvent.change(input, { target: { value: '把名字改成 teams' } });
    fireEvent.click(screen.getByTestId('composer-send'));
    await waitFor(() => expect(input.value).toBe(''));

    rerender(
      <Composer sessionId={SID} family="claude-code" onSent={NOOP} onSendFailed={onSendFailed} deliveredAt={Date.now()} />
    );
    await dropConnection();

    expect(screen.queryByTestId('composer-error')).toBeNull();
    expect(input.value).toBe('');
    expect(onSendFailed).not.toHaveBeenCalled();
  });

  it('同步引擎未启动时连接断开立即按大白话提示失败并完整退回原话（绝不暴露底层 Failed to fetch）', async () => {
    useSessionLedgerStore.getState().reset();
    resetInFlightRegistry();
    resetSessionSyncEngine();
    const dropConnection = stubDroppableSend();
    const onSendFailed = vi.fn();
    render(
      <Composer sessionId={SID} family="claude-code" onSent={NOOP} onSendFailed={onSendFailed} deliveredAt={null} />
    );
    const input = screen.getByTestId('composer-input') as HTMLTextAreaElement;
    fireEvent.change(input, { target: { value: '这句真没出去' } });
    fireEvent.click(screen.getByTestId('composer-send'));
    await waitFor(() => expect(input.value).toBe(''));
    await dropConnection();

    await waitFor(() => expect(screen.getByTestId('composer-error')).toBeTruthy());
    expect(screen.getByTestId('composer-error').textContent).not.toContain('Failed to fetch');
    expect(input.value).toBe('这句真没出去');
    expect(onSendFailed).toHaveBeenCalledTimes(1);
  });

  it('会话 A 发起请求后切到会话 B 撰写 prompt，A 的连接断开绝不污染 B，在 B 点发送只发 B 自己的草稿', async () => {
    useSessionLedgerStore.getState().reset();
    resetInFlightRegistry();
    resetSessionSyncEngine();
    let dropSessionA: (() => void) | null = null;
    const calls: Array<{ url: string; body: { text: string } }> = [];
    vi.stubGlobal(
      'fetch',
      vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        const body = JSON.parse(String(init?.body ?? '{}')) as { text: string };
        calls.push({ url, body });
        if (url.includes('/sessions/session-a/send')) {
          return new Promise<Response>((_, reject) => {
            dropSessionA = () => reject(new TypeError('Failed to fetch'));
          });
        }
        return Promise.resolve(okResponse());
      })
    );

    const onSendFailed = vi.fn();
    const { rerender } = render(
      <Composer
        sessionId="session-a"
        family="claude-code"
        onSent={NOOP}
        onSendFailed={onSendFailed}
        deliveredAt={null}
        answer={{
          text: '【answer】A · 立即重启 8093 服务生效 —— 执行 uv run frago server restart',
          at: 1,
        }}
      />
    );
    await waitFor(() => expect(calls).toHaveLength(1));
    expect(calls[0].url).toContain('/sessions/session-a/send');

    rerender(
      <Composer
        sessionId="session-b"
        family="claude-code"
        onSent={NOOP}
        onSendFailed={onSendFailed}
        deliveredAt={null}
        answer={null}
      />
    );
    const input = screen.getByTestId('composer-input') as HTMLTextAreaElement;
    fireEvent.change(input, { target: { value: '我在会话 B 里撰写的 prompt' } });

    await act(async () => {
      dropSessionA?.();
      await Promise.resolve();
    });

    expect(screen.queryByTestId('composer-error')).toBeNull();
    expect(screen.queryByTestId('composer-kept')).toBeNull();
    expect(input.value).toBe('我在会话 B 里撰写的 prompt');
    expect(onSendFailed).not.toHaveBeenCalled();

    fireEvent.click(screen.getByTestId('composer-send'));
    await waitFor(() => expect(calls).toHaveLength(2));
    expect(calls[1].url).toContain('/sessions/session-b/send');
    expect(calls[1].body.text).toBe('我在会话 B 里撰写的 prompt');
  });
});

describe('待发的气泡：与记录流里的「你说」同一种画法', () => {
  const WAITING = {
    id: 'out-1',
    text: '把 recipes 目录清一遍',
    attachments: 0,
    at: Date.now(),
    state: 'sent' as const,
  };
  const trail = (over: Partial<SendTrail> = {}): SendTrail => ({
    id: 'out-1',
    text: '把 recipes 目录清一遍',
    attachments: 0,
    recordId: null,
    midTurn: false,
    steps: { on_its_way: Date.now() },
    ...over,
  });

  it('发送中：虚线气泡，说清它离开了页面还没进会话；标题已说了这一档，步骤链不重复', () => {
    render(
      <Composer
        sessionId={SID}
        family="claude-code"
        onSent={NOOP}
        outbound={[WAITING]}
        trails={[trail()]}
      />
    );

    const bubble = screen.getByTestId('composer-outbound');
    expect(bubble.getAttribute('data-state')).toBe('sent');
    expect(bubble.className).toContain('border-dashed');
    expect(bubble.textContent).toContain('发送中');
    expect(bubble.textContent).toContain('正在送达会话，请稍候…');
    expect(bubble.textContent).toContain('把 recipes 目录清一遍');
    expect(bubble.textContent?.split('发送中').length).toBe(2);
    expect(screen.queryByTestId('send-progress')).toBeNull();
  });

  it('后台排队回执（非 midTurn）：显示「已在后台排队，当前轮结束后自动发送」', () => {
    render(
      <Composer
        sessionId={SID}
        family="claude-code"
        onSent={NOOP}
        outbound={[{ ...WAITING, state: 'queued' }]}
        trails={[trail({ midTurn: false, steps: { on_its_way: 1, queued: 2 } })]}
      />
    );
    const bubble = screen.getByTestId('composer-outbound');
    expect(bubble.textContent).toContain('已在后台排队，当前轮结束后自动发送');
  });

  it('已入队：实线中性框加时钟，不用绿', () => {
    render(
      <Composer
        sessionId={SID}
        family="claude-code"
        onSent={NOOP}
        outbound={[{ ...WAITING, state: 'queued' }]}
        trails={[trail({ midTurn: true, steps: { on_its_way: 1, queued: 2 } })]}
      />
    );

    const bubble = screen.getByTestId('composer-outbound');
    expect(bubble.getAttribute('data-state')).toBe('queued');
    // 标题写着已入队，步骤链只留之前那一步
    expect(bubble.textContent?.split('已入队').length).toBe(2);
    expect(screen.getByTestId('send-progress').getAttribute('data-step')).toBe('on_its_way');
    expect(bubble.textContent).toContain('已入队');
    expect(bubble.textContent).toContain('agent 还在处理你上一句');
    expect(bubble.className).not.toContain('border-dashed');
    // 排队不是成功，也不是动作：这一块里一处品牌绿都没有
    expect(bubble.outerHTML).not.toContain('accent-primary');
  });

  it('纯附件那一单没有正文，气泡照样说得清它是什么', () => {
    render(
      <Composer
        sessionId={SID}
        family="claude-code"
        onSent={NOOP}
        outbound={[{ ...WAITING, text: '', attachments: 2 }]}
      />
    );

    const bubble = screen.getByTestId('composer-outbound');
    expect(bubble.textContent).toContain('只有附件');
    expect(bubble.textContent).toContain('2');
  });

  it('一条都没有就什么都不画——输入区上方不该无故多出一块', () => {
    render(<Composer sessionId={SID} family="claude-code" onSent={NOOP} />);
    expect(screen.queryByTestId('composer-outbound')).toBeNull();
    expect(screen.queryByTestId('composer-moved-up')).toBeNull();
  });

  it('待发气泡全部落进记录流之后不再渲染 Show 提示条（方案 A 已移除）', () => {
    const { rerender } = render(
      <Composer
        sessionId={SID}
        family="claude-code"
        onSent={NOOP}
        outbound={[WAITING]}
        trails={[trail()]}
      />
    );
    expect(screen.getByTestId('composer-outbound')).toBeTruthy();

    rerender(
      <Composer
        sessionId={SID}
        family="claude-code"
        onSent={NOOP}
        outbound={[]}
        trails={[trail({ recordId: 'rec-9', steps: { on_its_way: 1, in_the_session: 2 } })]}
      />
    );
    expect(screen.queryByTestId('composer-outbound')).toBeNull();
    expect(screen.queryByTestId('composer-moved-up')).toBeNull();
    expect(screen.queryByTestId('composer-moved-up-show')).toBeNull();
  });

  it('发送中那颗按钮变灰，这一屏没有实心绿', async () => {
    vi.stubGlobal('fetch', vi.fn(() => new Promise<Response>(() => {})));
    render(<Composer sessionId={SID} family="claude-code" onSent={NOOP} />);
    fireEvent.change(screen.getByTestId('composer-input'), { target: { value: 'ping' } });
    expect(screen.getByTestId('composer-send').className).toContain('bg-accent-primary');
    fireEvent.click(screen.getByTestId('composer-send'));
    await waitFor(() =>
      expect(screen.getByTestId('composer-send').className).not.toContain('bg-accent-primary')
    );
    vi.unstubAllGlobals();
  });
});

describe('没发出去：报错条里带同一串步骤名', () => {
  it('✓ 发送中 › ✕ 没发出去，并说原文退回了输入框', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => failResponse('send failed: tmux 会话没起来'))
    );
    const failed: SendTrail = {
      id: 'out-1',
      text: 'x',
      attachments: 0,
      recordId: null,
      midTurn: false,
      steps: { on_its_way: 1, failed: 2 },
    };
    render(<Composer sessionId={SID} family="claude-code" onSent={NOOP} trails={[failed]} />);
    fireEvent.change(screen.getByTestId('composer-input'), { target: { value: 'x' } });
    fireEvent.click(screen.getByTestId('composer-send'));
    await waitFor(() => expect(screen.getByTestId('composer-error')).toBeTruthy());
    const bar = screen.getByTestId('composer-error');
    const progress = bar.querySelector('[data-testid=send-progress]');
    expect(progress?.textContent).toContain('发送中');
    expect(progress?.textContent).toContain('没发出去');
    expect(bar.textContent).toContain('一个字没丢');
    vi.unstubAllGlobals();
  });
});

/**
 * 上沿那条线上的小人。
 *
 * 他不表达任何新状态，所以用例只钉两件事：这一场在跑他就得在走，落下来他就得坐下；
 * 以及踱步这件事不许影响发不发得出去——跑着的时候照样能插话。
 */
describe('Composer 线上的小人', () => {
  it('会话在跑他就在走，会话落下他就坐下', () => {
    const { rerender } = render(
      <Composer sessionId={SID} family="claude-code" running onSent={NOOP} />
    );
    const pose = () =>
      screen.getByTestId('composer-walker').querySelector('[data-pose]')?.getAttribute('data-pose');
    expect(screen.getByTestId('composer-walker').getAttribute('data-walking')).toBe('yes');
    expect(pose()).toBe('walk');

    rerender(<Composer sessionId={SID} family="claude-code" running={false} onSent={NOOP} />);
    expect(screen.getByTestId('composer-walker').getAttribute('data-walking')).toBe('no');
    expect(pose()).toBe('rest');
  });

  it('他在走的时候照样发得出去——踱步不是闸门', () => {
    render(<Composer sessionId={SID} family="claude-code" running onSent={NOOP} />);
    fireEvent.change(screen.getByTestId('composer-input'), { target: { value: '插一句' } });
    expect((screen.getByTestId('composer-send') as HTMLButtonElement).disabled).toBe(false);
  });
});

/**
 * 他走的是来回，不是一路往一边。
 *
 * 每走完一段临时抽一个新落点，落点可能在他左边也可能在右边——所以方向自己就会翻。
 * 用例走十几段，两个方向都得出现过，且一段都不许迈出那条线的两端。
 */
describe('Composer 小人的走法', () => {
  it('十几段走下来两个方向都出现过，而且没有一段迈出线外', () => {
    vi.useFakeTimers();
    try {
      render(<Composer sessionId={SID} family="claude-code" running onSent={NOOP} />);
      const mark = screen.getByTestId('composer-walker').firstElementChild as HTMLElement;
      const readX = () => Number(/translateX\((-?[\d.]+)px\)/.exec(mark.style.transform)?.[1] ?? 0);

      const track: number[] = [readX()];
      for (let i = 0; i < 16; i += 1) {
        act(() => {
          vi.advanceTimersByTime(4000);
        });
        track.push(readX());
      }

      const moves = track.slice(1).map((x, i) => x - track[i]);
      expect(moves.some((d) => d > 0)).toBe(true);
      expect(moves.some((d) => d < 0)).toBe(true);
      expect(track.every((x) => x >= 0)).toBe(true);
    } finally {
      vi.useRealTimers();
    }
  });
});

describe('交接到新会话（按钮已降级至页头更多菜单）', () => {
  it('输入区不再渲染一级交接按钮，避免在发送按钮旁误触', () => {
    render(<Composer sessionId={SID} family="claude-code" onSent={NOOP} />);
    expect(screen.queryByTestId('composer-handoff')).toBeNull();
    const emptySend = screen.getByTestId('composer-send').className;
    expect(emptySend).not.toContain('bg-accent-primary');
    expect(emptySend).toContain('bg-bg-active');

    fireEvent.change(screen.getByTestId('composer-input'), { target: { value: '继续' } });
    expect(screen.getByTestId('composer-send').className).toContain('bg-accent-primary');
    expect(screen.queryByTestId('composer-handoff')).toBeNull();
  });
});

describe('决定卡片的答复', () => {
  it('输入框里有字时收到卡片答复：投出的是答复，框里的字原样留着', async () => {
    const onSent = vi.fn();
    const onSendStart = vi.fn(() => 'out-1');
    const { rerender } = render(
      <Composer sessionId={SID} family="claude-code" onSent={onSent} onSendStart={onSendStart} />
    );
    fireEvent.change(screen.getByTestId('composer-input'), { target: { value: '还没写完的一句' } });

    const answer = { text: '【answer】A · 发布 —— 打 v1.4.111 tag 并上传 PyPI，发出去收不回', at: 1 };
    rerender(
      <Composer
        sessionId={SID}
        family="claude-code"
        onSent={onSent}
        onSendStart={onSendStart}
        answer={answer}
      />
    );

    await waitFor(() => expect(onSent).toHaveBeenCalledTimes(1));
    expect(sentBody(fetchMock)).toEqual({ text: answer.text, images: [], documents: [], skills: [] });
    // 同一条出门路：信封照开
    expect(onSendStart).toHaveBeenCalledWith(answer.text, 0);
    expect((screen.getByTestId('composer-input') as HTMLTextAreaElement).value).toBe('还没写完的一句');
  });

  it('发送失败：框里有字就收着等重试，不覆盖人在打的字', async () => {
    fetchMock.mockImplementationOnce(async () => failResponse('send failed: tmux 会话没起来'));
    const onSendFailed = vi.fn();
    const { rerender } = render(
      <Composer sessionId={SID} family="claude-code" onSent={NOOP} onSendStart={() => 'out-9'} onSendFailed={onSendFailed} />
    );
    fireEvent.change(screen.getByTestId('composer-input'), { target: { value: '框里的字' } });
    rerender(
      <Composer
        sessionId={SID}
        family="claude-code"
        onSent={NOOP}
        onSendStart={() => 'out-9'}
        onSendFailed={onSendFailed}
        answer={{ text: '【answer】B · 先不发 —— 改动留在 main，不打 tag', at: 1 }}
      />
    );
    await waitFor(() => expect(onSendFailed).toHaveBeenCalledWith('out-9'));
    expect((screen.getByTestId('composer-input') as HTMLTextAreaElement).value).toBe('框里的字');
    expect(screen.getByTestId('composer-kept').textContent).toBe(i18n.t('workbench.composer.heldForRetry'));
  });

  it('卡片答复失败被暂存（held）且输入框有草稿时：点报错条「重试」重发卡片答复，点输入框「发送」则发框里草稿', async () => {
    fetchMock.mockImplementationOnce(async () => failResponse('send failed: 暂时失联'));
    const onSent = vi.fn();
    const { rerender } = render(
      <Composer sessionId={SID} family="claude-code" onSent={onSent} onSendStart={() => 'out-9'} />
    );
    const input = screen.getByTestId('composer-input') as HTMLTextAreaElement;
    fireEvent.change(input, { target: { value: '框里正在写的草稿' } });
    rerender(
      <Composer
        sessionId={SID}
        family="claude-code"
        onSent={onSent}
        onSendStart={() => 'out-9'}
        answer={{ text: '【answer】B · 先不发 —— 改动留在 main，不打 tag', at: 1 }}
      />
    );
    await waitFor(() => expect(screen.getByTestId('composer-kept')).toBeTruthy());

    // 1. 点报错条「重试」：重发的是暂存的卡片答复，框里草稿不动
    fetchMock.mockImplementationOnce(async () => failResponse('send failed: 再次失联'));
    fireEvent.click(screen.getByTestId('composer-retry'));
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2));
    expect(sentBody(fetchMock, 1).text).toBe('【answer】B · 先不发 —— 改动留在 main，不打 tag');
    expect(input.value).toBe('框里正在写的草稿');

    // 2. 此时暂存单仍在，用户点右下角绿色「发送」按钮，应当把输入框里的草稿发出去
    await waitFor(() => expect(screen.getByTestId('composer-kept')).toBeTruthy());
    fireEvent.click(screen.getByTestId('composer-send'));
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(3));
    expect(sentBody(fetchMock, 2).text).toBe('框里正在写的草稿');
    expect(input.value).toBe('');
  });
});

describe('文档批注打包填入输入框', () => {
  it('收到 packedPrompt 后直接填入输入框并显示关联存档条，点清空可一并清掉', () => {
    render(
      <Composer
        sessionId={SID}
        family="claude-code"
        onSent={NOOP}
        packedPrompt={{
          text: '【文档批注汇总】\n\n1. `a.py:L1`\n>>> 改这里',
          count: 1,
          tracePath: '~/.frago/sessions/claude-code/sid-1/file-annotations.json',
          at: 1,
        }}
      />
    );
    expect((screen.getByTestId('composer-input') as HTMLTextAreaElement).value).toContain(
      '【文档批注汇总】'
    );
    const bar = screen.getByTestId('composer-packed-bar');
    expect(bar.textContent).toContain('1');
    expect(bar.textContent).toContain('~/.frago/sessions/claude-code/sid-1/file-annotations.json');

    fireEvent.click(screen.getByTestId('composer-packed-clear'));
    expect(screen.queryByTestId('composer-packed-bar')).toBeNull();
    expect((screen.getByTestId('composer-input') as HTMLTextAreaElement).value).toBe('');
  });
});

describe('胶囊输入框（#sessions/top2-send）、运行态按钮状态机、快捷键契约与 Next Task 列表', () => {
  it('运行中空输入仅留纯「停止」键，有输入切「打断并发送」+「排队发送」，空闲态为标准「发送」，全站仅 Cmd/Ctrl+Enter 提交、Enter 不提交', async () => {
    fetchMock.mockImplementation(async (url: string) => {
      if (url.endsWith('/stop')) {
        return {
          ok: true,
          status: 200,
          json: async () => ({
            sid: SID,
            alive: true,
            busy: true,
            stopped: true,
            name: 'frago-test',
            via: 'tmux',
            error: null,
          }),
        } as unknown as Response;
      }
      return okResponse();
    });
    const onSent = vi.fn();
    const onEnqueue = vi.fn(async () => ({}));
    const onStopped = vi.fn();
    const { rerender } = render(
      <Composer
        sessionId={SID}
        family="claude-code"
        running
        onSent={onSent}
        onEnqueue={onEnqueue}
        onStopped={onStopped}
      />
    );

    // 1. 运行中 + 空输入：彻底移除冗余状态胶囊与快捷键条；右侧仅显示纯「停止」键
    expect(screen.queryByTestId('composer-state-chip')).toBeNull();
    expect(screen.queryByTestId('composer-kbd-hint')).toBeNull();
    expect(screen.queryByTestId('composer-interrupt-btn')).toBeNull();
    expect(screen.queryByTestId('composer-send')).toBeNull();
    expect(screen.getByTestId('composer-stop-btn').textContent).toContain('停止');

    // 点击纯「停止」键走 POST /stop { force: true } 并触发 onStopped
    fireEvent.click(screen.getByTestId('composer-stop-btn'));
    await waitFor(() => expect(onStopped).toHaveBeenCalledTimes(1));
    expect(fetchMock.mock.calls[0][0]).toContain(`/api/workbench/sessions/${SID}/stop`);
    expect(JSON.parse(fetchMock.mock.calls[0][1]?.body as string)).toEqual({ force: true });
    fetchMock.mockClear();

    const input = screen.getByTestId('composer-input') as HTMLTextAreaElement;
    expect(input.placeholder).toContain('发下一条消息');

    // 2. 运行中 + 有输入：切出中性「打断并发送」+ 品牌绿「排队发送」，隐藏纯「停止」键
    fireEvent.change(input, { target: { value: '等这轮结束后再跑这句' } });
    expect(screen.queryByTestId('composer-stop-btn')).toBeNull();
    expect(screen.getByTestId('composer-interrupt-btn').textContent).toContain('打断并发送');
    expect(screen.getByTestId('composer-send').textContent).toContain('排队发送');

    // 运行态单按 Enter 绝不触发排队或发送
    fireEvent.keyDown(input, { key: 'Enter' });
    expect(onEnqueue).not.toHaveBeenCalled();
    expect(fetchMock).not.toHaveBeenCalled();

    // 运行态按 Cmd+Enter 触发排队发送
    fireEvent.keyDown(input, { key: 'Enter', metaKey: true });
    await waitFor(() => expect(onEnqueue).toHaveBeenCalledTimes(1));
    expect(onEnqueue).toHaveBeenCalledWith('等这轮结束后再跑这句', [], [], []);
    expect(fetchMock).not.toHaveBeenCalled();
    expect(onSent).not.toHaveBeenCalled();
    expect(input.value).toBe('');

    // 草稿清空后立刻回落为纯「停止」键
    expect(screen.getByTestId('composer-stop-btn').textContent).toContain('停止');
    expect(screen.queryByTestId('composer-interrupt-btn')).toBeNull();

    // 运行态按 Ctrl+Enter 同样触发排队发送
    fireEvent.change(input, { target: { value: 'Windows/Linux Ctrl+Enter 排队' } });
    fireEvent.keyDown(input, { key: 'Enter', ctrlKey: true });
    await waitFor(() => expect(onEnqueue).toHaveBeenCalledTimes(2));

    // 3. 空闲态：标准「发送」按钮（空输入禁用、有输入激活），无停止/打断按钮
    rerender(
      <Composer
        sessionId={SID}
        family="claude-code"
        running={false}
        onSent={onSent}
        onEnqueue={onEnqueue}
        onStopped={onStopped}
      />
    );
    expect(screen.queryByTestId('composer-state-chip')).toBeNull();
    expect(screen.queryByTestId('composer-kbd-hint')).toBeNull();
    expect(screen.queryByTestId('composer-stop-btn')).toBeNull();
    expect(screen.queryByTestId('composer-interrupt-btn')).toBeNull();
    expect(screen.getByTestId('composer-send').textContent).toContain('发送');
    expect((screen.getByTestId('composer-send') as HTMLButtonElement).disabled).toBe(true);

    // 空闲态输入文字后，单按 Enter 绝不发送；Cmd/Ctrl+Enter 发送
    fireEvent.change(input, { target: { value: '直接开始本轮' } });
    expect((screen.getByTestId('composer-send') as HTMLButtonElement).disabled).toBe(false);
    fireEvent.keyDown(input, { key: 'Enter' });
    expect(fetchMock).not.toHaveBeenCalled();

    fireEvent.keyDown(input, { key: 'Enter', metaKey: true });
    await waitFor(() => expect(onSent).toHaveBeenCalledTimes(1));
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(sentBody(fetchMock).text).toBe('直接开始本轮');
  });

  it('行内防误触确认条区分队列 0 条与 N 条两套文案，支持 Esc 关闭及确认执行打断', async () => {
    fetchMock.mockImplementation(async (url: string) => {
      if (url.endsWith('/interrupt-send')) {
        return {
          ok: true,
          status: 200,
          json: async () => ({
            sid: SID,
            status: 'ok',
            mode: 'interrupt_and_restart',
            interrupted: true,
            abort_epoch: 1,
            preserved_queue_count: 2,
            queue_suspended: false,
            block_reason: null,
          }),
        } as unknown as Response;
      }
      return okResponse();
    });
    const onInterruptSent = vi.fn();
    const { rerender } = render(
      <Composer
        sessionId={SID}
        family="claude-code"
        running
        onSent={NOOP}
        onInterruptSent={onInterruptSent}
        queueItems={[]}
      />
    );

    const input = screen.getByTestId('composer-input') as HTMLTextAreaElement;
    fireEvent.change(input, { target: { value: '立即改做另一件事' } });

    // 1. 队列为 0 时展开确认条，检验 0 条文案 + Esc 收起
    fireEvent.click(screen.getByTestId('composer-interrupt-btn'));
    const dialog0 = screen.getByTestId('composer-interrupt-confirm');
    expect(dialog0.getAttribute('role')).toBe('alertdialog');
    expect(dialog0.textContent).toContain('确认打断当前执行并立即发送？');
    expect(dialog0.textContent).toContain('将中止正在运行的工具调用并重启本会话以注入此消息');

    fireEvent.keyDown(input, { key: 'Escape' });
    expect(screen.queryByTestId('composer-interrupt-confirm')).toBeNull();

    // 2. 队列为 2 条时展开确认条，检验 N 条文案并点击确认执行打断
    rerender(
      <Composer
        sessionId={SID}
        family="claude-code"
        running
        onSent={NOOP}
        onInterruptSent={onInterruptSent}
        queueItems={[
          { id: 'q-1', text: '排队任务一', skills: [], attachments: 0, created_at: 10 },
          { id: 'q-2', text: '排队任务二', skills: [], attachments: 0, created_at: 20 },
        ]}
      />
    );
    fireEvent.click(screen.getByTestId('composer-interrupt-btn'));
    const dialogN = screen.getByTestId('composer-interrupt-confirm');
    expect(dialogN.textContent).toContain('队列中仍有 2 条排队消息');
    expect(dialogN.textContent).toContain('已排队的 2 条排队消息会完整保留');

    fireEvent.click(screen.getByTestId('composer-interrupt-exec'));
    await waitFor(() => expect(onInterruptSent).toHaveBeenCalledTimes(1));
    expect(fetchMock.mock.calls[0][0]).toContain(`/api/workbench/sessions/${SID}/interrupt-send`);
    expect(input.value).toBe('');
    expect(screen.queryByTestId('composer-interrupt-confirm')).toBeNull();
  });

  it('忙碌态展示 Next Task 列表（无「最早」冗余徽标）、空闲态隐藏队列包装，且友好展示阻塞提示', () => {
    const onRemove = vi.fn();
    const onMove = vi.fn();
    const { rerender } = render(
      <Composer
        sessionId={SID}
        family="claude-code"
        running
        onSent={NOOP}
        queueBlockedByCard
        queueBlockReason="pending_decision_card"
        queueItems={[
          { id: 'q-1', text: '第一条待注入', skills: ['git-push'], attachments: 1, created_at: 10 },
          { id: 'q-2', text: '第二条待注入', skills: [], attachments: 0, created_at: 20 },
        ]}
        onRemoveQueueItem={onRemove}
        onMoveQueueItem={onMove}
      />
    );

    const queueBox = screen.getByTestId('session-message-queue');
    expect(queueBox.getAttribute('data-blocked-by-card')).toBe('yes');
    expect(screen.getByTestId('session-queue-count').textContent).toContain('2');
    expect(screen.getByTestId('session-queue-status').textContent).toContain('最后一轮');
    expect(screen.queryByTestId('session-queue-earliest-badge')).toBeNull();
    expect(screen.getByTestId('composer-server-block-reason').textContent).toContain(
      '当前存在待确认卡片'
    );

    const items = screen.getAllByTestId('session-queue-item');
    expect(items).toHaveLength(2);
    expect(items[0].getAttribute('data-earliest')).toBe('yes');
    expect(items[0].textContent).toContain('第一条待注入');
    expect(items[0].textContent).toContain('/git-push');
    expect(items[1].getAttribute('data-earliest')).toBe('no');

    fireEvent.click(screen.getByTestId('session-queue-down-0'));
    expect(onMove).toHaveBeenCalledWith('q-1', 'down');

    const deleteButtons = screen.getAllByTestId('session-queue-delete');
    fireEvent.click(deleteButtons[0]);
    expect(onRemove).toHaveBeenCalledWith('q-1');

    // 空闲态若仍有排队项（如待拍板卡暂停了自动注入），队列条保持可见以便查看或撤销
    rerender(
      <Composer
        sessionId={SID}
        family="claude-code"
        running={false}
        onSent={NOOP}
        queueItems={[
          { id: 'q-1', text: '第一条待注入', skills: ['git-push'], attachments: 1, created_at: 10 },
        ]}
      />
    );
    expect(screen.getByTestId('session-message-queue')).toBeTruthy();
    expect(screen.getByTestId('session-queue-count').textContent).toContain('1');
  });

  it('胶囊静默态有排队项时挂载附件仍自动展开且移除后回缩，同时不展示冗余角标', async () => {
    const { container } = render(
      <Composer
        sessionId={SID}
        family="claude-code"
        running={false}
        onSent={NOOP}
        onEnqueue={vi.fn(async () => ({}))}
        queueItems={[
          { id: 'q-1', text: '排队任务', skills: [], attachments: 0, created_at: 10 },
        ]}
      />
    );
    expect(screen.getByTestId('composer-shell').getAttribute('data-expanded')).toBe('no');
    expect(screen.queryByTestId('composer-enqueue-badge')).toBeNull();

    const fileInput = container.querySelector('[data-testid="composer-file"]') as HTMLInputElement;
    const f = new File([new Uint8Array([1, 2, 3])], 'note.txt', { type: 'text/plain' });
    fireEvent.change(fileInput, { target: { files: [f] } });

    await waitFor(() =>
      expect(screen.getByTestId('composer-shell').getAttribute('data-expanded')).toBe('yes')
    );

    const removeBtn = screen.getByLabelText('移除 note.txt');
    fireEvent.click(removeBtn);
    await waitFor(() =>
      expect(screen.getByTestId('composer-shell').getAttribute('data-expanded')).toBe('no')
    );
  });

  it('空输入框 scrollHeight > 32 时 Ctrl+Enter 发送清空不触发无限重渲染（React #185 回归）', async () => {
    const desc = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'scrollHeight');
    Object.defineProperty(HTMLTextAreaElement.prototype, 'scrollHeight', {
      configurable: true,
      get: () => 44,
    });
    try {
      const onSent = vi.fn();
      render(<Composer sessionId={SID} family="claude-code" onSent={onSent} />);
      const input = screen.getByTestId('composer-input') as HTMLTextAreaElement;
      fireEvent.change(input, { target: { value: '这是一段超过十个字的正常测试消息' } });
      expect(screen.getByTestId('composer-shell').getAttribute('data-expanded')).toBe('yes');

      fireEvent.keyDown(input, { key: 'Enter', ctrlKey: true });
      await waitFor(() => expect(onSent).toHaveBeenCalledTimes(1));
      expect(input.value).toBe('');
      expect(screen.getByTestId('composer-shell').getAttribute('data-expanded')).toBe('no');
    } finally {
      if (desc) {
        Object.defineProperty(HTMLTextAreaElement.prototype, 'scrollHeight', desc);
      } else {
        delete (HTMLTextAreaElement.prototype as unknown as { scrollHeight?: number }).scrollHeight;
      }
    }
  });

  it('乐观排队项实态落位（零转圈、零「入队中…」、零虚化，支持编辑回填与撤销），入队失败时无损回滚草稿', async () => {
    const onRemove = vi.fn();
    const onMove = vi.fn();
    const onEnqueue = vi.fn(async () => {
      throw new Error('网络抖动');
    });
    render(
      <Composer
        sessionId={SID}
        family="claude-code"
        running
        onSent={NOOP}
        onEnqueue={onEnqueue}
        onRemoveQueueItem={onRemove}
        onMoveQueueItem={onMove}
        queueItems={[
          {
            id: 'q-real-1',
            text: '已落盘任务',
            skills: [],
            attachments: 0,
            created_at: 1000,
          },
          {
            id: 'optimistic-1',
            text: '正在提交的新任务',
            skills: [],
            attachments: 0,
            created_at: 2000,
            optimistic: true,
          },
        ]}
      />
    );

    const rows = screen.getAllByTestId('session-queue-item');
    expect(rows).toHaveLength(2);
    expect(rows[0].getAttribute('data-optimistic')).toBe('no');
    expect(rows[1].getAttribute('data-optimistic')).toBe('yes');
    // 零转圈、零「入队中…」、零虚化
    expect(screen.queryByTestId('session-queue-optimistic-status')).toBeNull();
    expect(rows[1].className).not.toContain('opacity-75');
    // 已落盘条目与乐观条目均支持编辑回填与撤销
    expect(screen.getAllByTestId('session-queue-edit')).toHaveLength(2);
    expect(screen.getAllByTestId('session-queue-delete')).toHaveLength(2);

    // 点击乐观条目的「编辑」会回填文本至输入框并触发撤销
    fireEvent.click(screen.getAllByTestId('session-queue-edit')[1]);
    expect(onRemove).toHaveBeenCalledWith('optimistic-1');
    const input = screen.getByTestId('composer-input') as HTMLTextAreaElement;
    expect(input.value).toBe('正在提交的新任务');

    // 验证入队失败回滚草稿并保持单一提示通道
    fireEvent.change(input, { target: { value: '失败后应回滚的草稿' } });
    fireEvent.click(screen.getByTestId('composer-send'));
    await waitFor(() => expect(onEnqueue).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(input.value).toBe('失败后应回滚的草稿'));
    // P0-3 / R3-C5：排队失败由 L3 账本 + 单一 ComposerNotice 统一承接，不在 Composer 内叠出第二条错误条
    expect(screen.queryByTestId('composer-queue-error')).toBeNull();
  });

  it('PM-RELEASE-20261218-AGY-QUEUE-CIRCUIT-1-FE：故障熔断态复用 ComposerNotice 与队列条暂停文案，不裸露英文码、不叠双条、不增队列条按钮', async () => {
    const onResume = vi.fn();
    const q1 = {
      id: 'q-fault-1',
      text: '待投递队首消息',
      skills: [],
      attachments: 0,
      created_at: 1000,
    };

    const notice = {
      text: i18n.t('workbench.composer.blockReasons.submit_view_drifted'),
      tone: 'error' as const,
      actionLabel: i18n.t('workbench.notice.resumeQueueAction'),
      onAction: onResume,
    };

    const { rerender } = render(
      <Composer
        sessionId={SID}
        family="agy"
        onSent={NOOP}
        notice={notice}
        queueItems={[q1]}
        queueSuspended
        queueBlockReason="submit_view_drifted"
        onRemoveQueueItem={NOOP}
      />
    );

    // 1. ComposerNotice 展示中文大白话与「恢复队列」动作按钮，绝不暴露英文内部码
    const noticeEl = screen.getByTestId('composer-notice');
    expect(noticeEl.getAttribute('data-tone')).toBe('error');
    expect(noticeEl.textContent).toContain(
      '当前终端画面切到了列表分栏，已暂停自动投递以免误操作。可点击右侧恢复重试，或在下方撤销队首消息。'
    );
    expect(noticeEl.textContent).not.toContain('submit_view_drifted');
    const actionBtn = screen.getByTestId('composer-notice-action');
    expect(actionBtn.textContent).toBe('恢复队列');
    fireEvent.click(actionBtn);
    expect(onResume).toHaveBeenCalledTimes(1);

    // 2. 既有 ComposerNotice 已承接时，上方不再叠出第二条 composer-server-block-reason
    expect(screen.queryByTestId('composer-server-block-reason')).toBeNull();

    // 3. 队列条顶栏文案替换为「投递异常，队列已暂停保护」，且队列条内仅保留原有撤销按钮（零新增按钮/标签）
    const queueStatus = screen.getByTestId('session-queue-status');
    expect(queueStatus.textContent).toBe('投递异常，队列已暂停保护');
    const queueBar = screen.getByTestId('session-message-queue');
    expect(queueBar.querySelectorAll('button')).toHaveLength(1);
    expect(screen.getByTestId('session-queue-delete')).toBeTruthy();

    // 4. queue_retry_circuit_open 同样展示保护文案，普通 queue_suspended 保持原「打断消息」提示
    rerender(
      <Composer
        sessionId={SID}
        family="agy"
        onSent={NOOP}
        queueItems={[q1]}
        queueSuspended
        queueBlockReason="queue_retry_circuit_open"
        onRemoveQueueItem={NOOP}
      />
    );
    expect(screen.getByTestId('session-queue-status').textContent).toBe(
      '投递异常，队列已暂停保护'
    );
    // 即使单独渲染不传 notice，也不会裸露英文内部码
    const fallbackBlock = screen.getByTestId('composer-server-block-reason');
    expect(fallbackBlock.textContent).toBe(
      '队首消息连续投递未成功，队列已自动暂停保护。可点击右侧恢复重试，或在下方撤销该消息以继续后续队列。'
    );
    expect(fallbackBlock.textContent).not.toContain('queue_retry_circuit_open');

    rerender(
      <Composer
        sessionId={SID}
        family="agy"
        onSent={NOOP}
        queueItems={[q1]}
        queueSuspended
        queueBlockReason="queue_suspended"
        onRemoveQueueItem={NOOP}
      />
    );
    expect(screen.getByTestId('session-queue-status').textContent).toBe(
      '已暂停自动发送，等待当前打断消息完成'
    );

    // 5. 切英文验证顶栏与大白话文案
    await act(async () => {
      await i18n.changeLanguage('en');
    });
    rerender(
      <Composer
        sessionId={SID}
        family="agy"
        onSent={NOOP}
        notice={{
          text: i18n.t('workbench.composer.blockReasons.queue_retry_circuit_open'),
          tone: 'error',
          actionLabel: i18n.t('workbench.notice.resumeQueueAction'),
          onAction: onResume,
        }}
        queueItems={[q1]}
        queueSuspended
        queueBlockReason="queue_retry_circuit_open"
        onRemoveQueueItem={NOOP}
      />
    );
    expect(screen.getByTestId('session-queue-status').textContent).toBe(
      'Delivery issue — queue paused for protection'
    );
    expect(screen.getByTestId('composer-notice-action').textContent).toBe('Resume Queue');
    await act(async () => {
      await i18n.changeLanguage('zh');
    });
  });

  it('PM-RELEASE-20261219-SEND-ERROR-CONTRACT-1：三类 409 直发失败精细展示受控文案、不叠出队列熔断条、且未知 block_reason 绝不裸显英文码', async () => {
    // 1. busy (409 + block_reason=running + error_kind=busy)
    fetchMock.mockImplementationOnce(
      async () =>
        ({
          ok: false,
          status: 409,
          json: async () => ({
            detail: 'RAW_DETAIL_SHOULD_NOT_LEAK',
            block_reason: 'running',
            error_kind: 'busy',
          }),
        }) as unknown as Response
    );
    const { unmount } = render(<Composer sessionId={SID} family="agy" onSent={NOOP} />);
    fireEvent.change(screen.getByTestId('composer-input'), { target: { value: '忙态保留草稿' } });
    fireEvent.click(screen.getByTestId('composer-send'));

    await waitFor(() => expect(screen.getByTestId('composer-error')).toBeTruthy());
    const busyErrText = screen.getByTestId('composer-error').textContent ?? '';
    expect(busyErrText).toContain('没发出去：会话终端正在处理上一条内容，已保留输入，可稍后重试或改用排队发送');
    expect(busyErrText).not.toContain('RAW_DETAIL_SHOULD_NOT_LEAK');
    expect(busyErrText).not.toContain('消息已加入排队');
    expect(screen.queryByTestId('composer-server-block-reason')).toBeNull();
    expect((screen.getByTestId('composer-input') as HTMLTextAreaElement).value).toBe('忙态保留草稿');
    unmount();

    // 2. view_drifted (409 + block_reason=submit_view_drifted + error_kind=view_drifted)
    useSessionLedgerStore.getState().reset();
    fetchMock.mockImplementationOnce(
      async () =>
        ({
          ok: false,
          status: 409,
          json: async () => ({
            detail: 'RAW_DRIFT_DETAIL',
            block_reason: 'submit_view_drifted',
            error_kind: 'view_drifted',
          }),
        }) as unknown as Response
    );
    const viewRender = render(<Composer sessionId={SID} family="agy" onSent={NOOP} />);
    fireEvent.change(screen.getByTestId('composer-input'), { target: { value: '视图偏离保留草稿' } });
    fireEvent.click(screen.getByTestId('composer-send'));

    await waitFor(() => expect(screen.getByTestId('composer-error')).toBeTruthy());
    const driftErrText = screen.getByTestId('composer-error').textContent ?? '';
    expect(driftErrText).toContain(
      '没发出去：终端画面已切离原对话，已拦截发送以免串号并保留输入；请切回原对话或重开终端后再试'
    );
    expect(driftErrText).not.toContain('RAW_DRIFT_DETAIL');
    expect(driftErrText).not.toContain('submit_view_drifted');
    expect(driftErrText).not.toContain('恢复重试');
    // 直发失败时严禁叠出第二条 composer-server-block-reason，也严禁借壳弹出队列熔断文案
    expect(screen.queryByTestId('composer-server-block-reason')).toBeNull();
    expect((screen.getByTestId('composer-input') as HTMLTextAreaElement).value).toBe('视图偏离保留草稿');
    viewRender.unmount();

    // 3. submit_unconfirmed (409 + block_reason=null + error_kind=submit_unconfirmed)
    useSessionLedgerStore.getState().reset();
    fetchMock.mockImplementationOnce(
      async () =>
        ({
          ok: false,
          status: 409,
          json: async () => ({
            detail: 'RAW_UNCONFIRMED_DETAIL',
            block_reason: null,
            error_kind: 'submit_unconfirmed',
          }),
        }) as unknown as Response
    );
    const unconfRender = render(<Composer sessionId={SID} family="agy" onSent={NOOP} />);
    fireEvent.change(screen.getByTestId('composer-input'), { target: { value: '未确认保留草稿' } });
    fireEvent.click(screen.getByTestId('composer-send'));

    await waitFor(() => expect(screen.getByTestId('composer-error')).toBeTruthy());
    const unconfErrText = screen.getByTestId('composer-error').textContent ?? '';
    expect(unconfErrText).toContain(
      '没发出去：内容已送至终端但未确认进入对话记录，已保留输入；请确认终端状态后再试'
    );
    expect(unconfErrText).not.toContain('submit_unconfirmed');
    expect(screen.queryByTestId('composer-server-block-reason')).toBeNull();
    expect((screen.getByTestId('composer-input') as HTMLTextAreaElement).value).toBe('未确认保留草稿');
    unconfRender.unmount();

    // 4. PM-RELEASE-20261225-COLD-START-RESUME-2：新增三档冷启动 409 错误码（严守 R3-C5，零 detail 透传，不触发队列熔断横幅，草稿 100% 保留）
    const coldStartCases = [
      {
        errorKind: 'session_record_missing',
        rawDetail: 'RAW_MISSING_RECORD_UUID_1234',
        draft: '原记录缺失保留草稿',
        expectedCopy: '没发出去：原会话记录已不存在或无法读取，已保留输入内容，请新建任务继续',
      },
      {
        errorKind: 'startup_auth_or_trust_blocked',
        rawDetail: 'RAW_TRUST_DIALOG_BLOCKED',
        draft: '授权信任阻断保留草稿',
        expectedCopy: '没发出去：代理需要先完成登录授权或确认目录信任，已保留输入内容，完成授权后再试',
      },
      {
        errorKind: 'startup_process_exited',
        rawDetail: 'RAW_PROCESS_EXITED_RC1',
        draft: '进程早退保留草稿',
        expectedCopy: '没发出去：代理进程启动后立即退出，已保留输入内容；请重试或查看服务日志后再试',
      },
    ] as const;

    for (const tc of coldStartCases) {
      useSessionLedgerStore.getState().reset();
      fetchMock.mockImplementationOnce(
        async () =>
          ({
            ok: false,
            status: 409,
            json: async () => ({
              detail: tc.rawDetail,
              block_reason: null,
              error_kind: tc.errorKind,
            }),
          }) as unknown as Response
      );
      const coldRender = render(<Composer sessionId={SID} family="claude-code" onSent={NOOP} />);
      fireEvent.change(screen.getByTestId('composer-input'), { target: { value: tc.draft } });
      fireEvent.click(screen.getByTestId('composer-send'));

      await waitFor(() => expect(screen.getByTestId('composer-error')).toBeTruthy());
      const errText = screen.getByTestId('composer-error').textContent ?? '';
      expect(errText).toContain(tc.expectedCopy);
      expect(errText).not.toContain(tc.rawDetail);
      expect(errText).not.toContain(tc.errorKind);
      expect(screen.queryByTestId('composer-server-block-reason')).toBeNull();
      expect((screen.getByTestId('composer-input') as HTMLTextAreaElement).value).toBe(tc.draft);
      coldRender.unmount();
    }

    // 5. 任何未登记的英文 block_reason 都绝不裸显在界面上
    useSessionLedgerStore.getState().reset();
    const unknownBlockRender = render(
      <Composer
        sessionId={SID}
        family="agy"
        onSent={NOOP}
        queueBlockReason="unregistered_internal_block_code"
      />
    );
    expect(screen.queryByTestId('composer-server-block-reason')).toBeNull();
    expect(unknownBlockRender.container.textContent).not.toContain(
      'unregistered_internal_block_code'
    );
    unknownBlockRender.unmount();
  });

  it('PM-RELEASE-20261230-ONTOLOGY-STARTUP-READINESS-1：409 新增启动诊断 reason_code 精细展示双语受控文案且草稿完好不泄露内部字段', async () => {
    const startupReadinessCases = [
      {
        errorKind: 'startup_auth_or_trust_blocked',
        reasonCode: 'startup_onboarding_required',
        rawDetail: 'RAW_AGY_ONBOARDING_LEAK',
        draft: '首启引导保留草稿',
        expectedCopy: '代理首次启动停留在初始化引导屏，已保留输入内容；请先在终端运行一次完成初始设置后再试',
      },
      {
        errorKind: 'startup_modal_blocked',
        reasonCode: 'startup_modal_blocked',
        rawDetail: 'RAW_MODAL_LEAK',
        draft: '交互弹窗保留草稿',
        expectedCopy: '代理启动时停留在交互确认弹窗，已保留输入内容；请查看终端状态或工具配置后再试',
      },
      {
        errorKind: 'startup_auth_or_trust_blocked',
        reasonCode: 'startup_single_writer_locked',
        rawDetail: 'RAW_LOCKED_LEAK',
        draft: '单写者锁保留草稿',
        expectedCopy: '该会话正在其他终端窗口中打开，已保留输入内容；请先关闭外部窗口后再从此工作台发送',
      },
      {
        errorKind: 'startup_quota_or_billing_blocked',
        reasonCode: 'startup_quota_or_billing_blocked',
        rawDetail: 'RAW_QUOTA_LEAK',
        draft: '额度受限保留草稿',
        expectedCopy: '当前账号额度不足或订阅已失效，已保留输入内容；请检查套餐额度或切换可用模型连接后再试',
      },
    ] as const;

    for (const tc of startupReadinessCases) {
      useSessionLedgerStore.getState().reset();
      fetchMock.mockImplementationOnce(
        async () =>
          ({
            ok: false,
            status: 409,
            json: async () => ({
              detail: tc.rawDetail,
              block_reason: null,
              error_kind: tc.errorKind,
              reason_code: tc.reasonCode,
            }),
          }) as unknown as Response
      );
      const rendered = render(<Composer sessionId={SID} family="agy" onSent={NOOP} />);
      fireEvent.change(screen.getByTestId('composer-input'), { target: { value: tc.draft } });
      fireEvent.click(screen.getByTestId('composer-send'));

      await waitFor(() => expect(screen.getByTestId('composer-error')).toBeTruthy());
      const errText = screen.getByTestId('composer-error').textContent ?? '';
      expect(errText).toContain(tc.expectedCopy);
      expect(errText).not.toContain(tc.rawDetail);
      expect(errText).not.toContain(tc.reasonCode);
      expect(errText).not.toContain(tc.errorKind);
      expect(screen.queryByTestId('composer-server-block-reason')).toBeNull();
      expect((screen.getByTestId('composer-input') as HTMLTextAreaElement).value).toBe(tc.draft);
      rendered.unmount();
    }
  });
});
