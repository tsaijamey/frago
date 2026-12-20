/**
 * 输入区的两件新事：接住记录流引过来的那段话，以及高度跟着内容走。
 *
 * 三条硬要求：
 *
 * 1. 引用落进输入框的形状是三引号包住原话、下面一行 `>>> `，光标停在 `>>> ` 后面，
 *    框当场拿到焦点——按完能直接接着打字，不用再点一下。
 * 2. 同一段话连引两次是两次，接在已有内容后面，一个字都不覆盖。
 * 3. 高度在两行与九行之间随内容走，到九行封顶、框内自己滚。
 *
 * jsdom 不排版，`scrollHeight` 恒为 0，量不出真实高度。这里给它换一个按行数算的替身：
 * 高度契约（两行起、九行封顶、一行 24 像素）本来就是按行数写的，换成行数照样核得住。
 */

import { afterAll, beforeAll, describe, expect, it, vi } from 'vitest';
import { act, fireEvent, render, screen } from '@testing-library/react';
import Composer from '../Composer';
import type { ComposerQuoteItem } from '@/utils/textQuoteBlocks';
import i18n from '@/i18n';

const SID = '00a02979-7eb4-5c70-94ae-867c8281e3f6';
const NOOP = () => {};
const LINE_PX = 24;

let restoreScrollHeight: (() => void) | null = null;

beforeAll(async () => {
  await i18n.changeLanguage('zh');
  const original = Object.getOwnPropertyDescriptor(HTMLElement.prototype, 'scrollHeight');
  Object.defineProperty(HTMLTextAreaElement.prototype, 'scrollHeight', {
    configurable: true,
    get(this: HTMLTextAreaElement) {
      return this.value.split('\n').length * LINE_PX;
    },
  });
  restoreScrollHeight = () => {
    delete (HTMLTextAreaElement.prototype as unknown as Record<string, unknown>).scrollHeight;
    if (original) Object.defineProperty(HTMLElement.prototype, 'scrollHeight', original);
  };
});

afterAll(() => {
  restoreScrollHeight?.();
});

function box() {
  return screen.getByTestId('composer-input') as HTMLTextAreaElement;
}

function mount(quote: { text: string; at: number } | null) {
  return render(
    <Composer sessionId={SID} family="claude-code" quote={quote} onSent={NOOP} />
  );
}

describe('引用落进输入框', () => {
  it('单条引用直接以完整成对引用—批注卡挂载，光标自动落进卡片批注输入区，支持展开与移除', () => {
    const view = mount(null);
    view.rerender(
      <Composer sessionId={SID} family="claude-code" quote={{ text: '收尾闸门拦下了\n第二行详情', at: 1 }} onSent={NOOP} />
    );
    const el = box();
    expect(el.value).toBe('');
    const noteInput = screen.getByTestId('pq-note-input') as HTMLTextAreaElement;
    expect(noteInput.value).toBe('');
    expect(document.activeElement).toBe(noteInput);

    const card = screen.getByTestId('text-quote');
    expect(card.className).toContain('border-border-color');
    expect(card.className).toContain('bg-bg-subtle');
    expect(card.contains(noteInput)).toBe(true);
    expect(screen.getByTestId('text-quote-preview').textContent).toBe('收尾闸门拦下了 第二行详情');
    expect(screen.getByTestId('text-quote-count').textContent).toContain('2');

    // 直接打字应落在引用卡片内部的批注区域，而不是外部主输入框
    fireEvent.change(noteInput, { target: { value: 'A' } });
    expect(noteInput.value).toBe('A');
    expect(el.value).toBe('');

    // 点击展开完整引用内容
    expect(screen.queryByTestId('text-quote-expanded')).toBeNull();
    fireEvent.click(screen.getByTestId('text-quote-toggle'));
    expect(screen.getByTestId('text-quote-expanded').textContent).toBe('收尾闸门拦下了\n第二行详情');
    expect(card.contains(screen.getByTestId('pq-note-input'))).toBe(true);

    // 点击 × 移除引用
    fireEvent.click(screen.getByTestId('text-quote-remove'));
    expect(screen.queryByTestId('text-quote')).toBeNull();
  });

  it('保留打字区已有内容不覆盖，同一段话连引两次也叠加为两张引用卡', () => {
    const view = mount(null);
    act(() => {
      fireEvent.change(box(), { target: { value: '先说一句' } });
    });
    view.rerender(
      <Composer sessionId={SID} family="claude-code" quote={{ text: '配方', at: 1 }} onSent={NOOP} />
    );
    expect(box().value).toBe('先说一句');
    expect(screen.getAllByTestId('text-quote')).toHaveLength(1);
    view.rerender(
      <Composer sessionId={SID} family="claude-code" quote={{ text: '配方', at: 2 }} onSent={NOOP} />
    );
    expect(box().value).toBe('先说一句');
    expect(screen.getAllByTestId('text-quote')).toHaveLength(2);
  });

  it('暂存列表填入的那一份带着想法：原文挂载为顶部引用卡，想法直接填入卡片专属批注位而不污染主输入框', () => {
    const view = mount(null);
    view.rerender(
      <Composer
        sessionId={SID}
        family="claude-code"
        quote={{ text: '第二个决策点', note: '倾向选乙', sourceMarkId: 'mk-2', at: 1 }}
        onSent={NOOP}
      />
    );
    expect(screen.getByTestId('text-quote-preview').textContent).toBe('第二个决策点');
    expect(screen.getByTestId('pq-source-stack').textContent).toBe('暂存');
    const noteInput = screen.getByTestId('pq-note-input') as HTMLTextAreaElement;
    expect(noteInput.value).toBe('倾向选乙');
    expect(document.activeElement).toBe(noteInput);
    expect(box().value).toBe('');
  });
});

describe('输入框的高度', () => {
  it('compact 静默空态是单行胶囊（24px）', () => {
    mount(null);
    expect(box().style.height).toBe(`${1 * LINE_PX}px`);
    expect(screen.getByTestId('composer-shell').getAttribute('data-expanded')).toBe('no');
  });

  it('打到五行就有五行高并进入展开态，框内不滚', () => {
    mount(null);
    act(() => {
      fireEvent.change(box(), { target: { value: 'a\nb\nc\nd\ne' } });
    });
    expect(box().style.height).toBe(`${5 * LINE_PX}px`);
    expect(box().style.overflowY).toBe('hidden');
    expect(screen.getByTestId('composer-shell').getAttribute('data-expanded')).toBe('yes');
  });

  it('超过九行封在九行，多出来的由框内自己滚', () => {
    mount(null);
    act(() => {
      fireEvent.change(box(), {
        target: { value: Array.from({ length: 30 }, (_, i) => `第 ${i} 行`).join('\n') },
      });
    });
    expect(box().style.height).toBe(`${9 * LINE_PX}px`);
    expect(box().style.overflowY).toBe('auto');
  });

  it('删回单行安全阈值后要回缩回 24px 胶囊态，不许停在长过的那个高度上', () => {
    mount(null);
    act(() => {
      fireEvent.change(box(), { target: { value: 'a\nb\nc\nd\ne\nf' } });
    });
    expect(box().style.height).toBe(`${6 * LINE_PX}px`);
    act(() => {
      fireEvent.change(box(), { target: { value: 'a' } });
    });
    expect(box().style.height).toBe(`${1 * LINE_PX}px`);
    expect(screen.getByTestId('composer-shell').getAttribute('data-expanded')).toBe('no');
  });

  it('单行胶囊与展开态切换时保持同一个 textarea DOM 节点与焦点不丢失', () => {
    mount(null);
    const elBefore = box();
    act(() => {
      elBefore.focus();
      fireEvent.change(elBefore, { target: { value: '第一行\n第二行' } });
    });
    expect(screen.getByTestId('composer-shell').getAttribute('data-expanded')).toBe('yes');
    expect(box()).toBe(elBefore);
    expect(document.activeElement).toBe(elBefore);

    act(() => {
      fireEvent.change(elBefore, { target: { value: '' } });
    });
    expect(screen.getByTestId('composer-shell').getAttribute('data-expanded')).toBe('no');
    expect(box()).toBe(elBefore);
    expect(document.activeElement).toBe(elBefore);
  });

  it('IME 合成期间冻结形态切换，compositionEnd 后再结算展开态', () => {
    // 临时让长单行（无换行）在非合成态下触发折行展开
    const prevDesc = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'scrollHeight');
    Object.defineProperty(HTMLTextAreaElement.prototype, 'scrollHeight', {
      configurable: true,
      get(this: HTMLTextAreaElement) {
        return this.value.length > 12 ? 2 * LINE_PX : LINE_PX;
      },
    });
    try {
      mount(null);
      const el = box();
      act(() => {
        fireEvent.compositionStart(el);
        fireEvent.change(el, { target: { value: 'nihaozhongwenpinyinshuruchangdu' } });
      });
      // 合成过程中禁止切换形态
      expect(screen.getByTestId('composer-shell').getAttribute('data-expanded')).toBe('no');

      act(() => {
        fireEvent.compositionEnd(el);
      });
      expect(screen.getByTestId('composer-shell').getAttribute('data-expanded')).toBe('yes');
    } finally {
      if (prevDesc) Object.defineProperty(HTMLTextAreaElement.prototype, 'scrollHeight', prevDesc);
    }
  });

  it('滞回锁防抖：因折行展开后，删回 12 字（单行）仍保持展开，缩至 <=10 字或清空后回缩', () => {
    const prevDesc = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'scrollHeight');
    Object.defineProperty(HTMLTextAreaElement.prototype, 'scrollHeight', {
      configurable: true,
      get(this: HTMLTextAreaElement) {
        return this.value.length > 20 ? 2 * LINE_PX : LINE_PX;
      },
    });
    try {
      mount(null);
      const el = box();
      act(() => {
        fireEvent.change(el, { target: { value: '超过二十个字符从而触发单行溢出折入第二行再多加几个字' } });
      });
      expect(screen.getByTestId('composer-shell').getAttribute('data-expanded')).toBe('yes');

      // 删回 12 字（此时 scrollHeight 为 24，但仍在滞回缓冲区 > 10 字内，不许震荡回缩）
      act(() => {
        fireEvent.change(el, { target: { value: '十二个字滞回缓冲测试文本' } });
      });
      expect(screen.getByTestId('composer-shell').getAttribute('data-expanded')).toBe('yes');

      // 进一步缩减到 6 字（<= 10 字安全阈值），平滑回缩回单行胶囊
      act(() => {
        fireEvent.change(el, { target: { value: '缩到六个字符' } });
      });
      expect(screen.getByTestId('composer-shell').getAttribute('data-expanded')).toBe('no');
      expect(el.style.height).toBe(`${1 * LINE_PX}px`);
    } finally {
      if (prevDesc) Object.defineProperty(HTMLTextAreaElement.prototype, 'scrollHeight', prevDesc);
    }
  });
});

describe('批注打包与粘贴三引号拆解为引用卡片', () => {
  it('收到带 """ 块的 packedPrompt 时按成对结构还原到各自引用卡（含 sourceFile 与批注），主框仅留全局头尾', () => {
    render(
      <Composer
        sessionId={SID}
        family="claude-code"
        onSent={NOOP}
        packedPrompt={{
          text: '【文档批注汇总】\n\n1. `~/a.py:L1`\n"""\nx = 1\ny = 2\n"""\n>>> 提取成配置\n\n2. `~/b.py:L8`\n"""\nbar()\n"""\n>>> 改异步\n\n请按以上批注逐项处理。',
          count: 2,
          tracePath: '~/.frago/sessions/claude-code/sid/file-annotations.json',
          at: 101,
        }}
      />
    );
    expect(screen.getAllByTestId('text-quote')).toHaveLength(2);
    const previews = screen.getAllByTestId('text-quote-preview').map((n) => n.textContent);
    expect(previews).toEqual(['x = 1 y = 2', 'bar()']);
    const sourceFiles = screen.getAllByTestId('pq-source-file').map((n) => n.textContent);
    expect(sourceFiles).toEqual(['~/a.py:L1', '~/b.py:L8']);
    const notes = screen
      .getAllByTestId('pq-note-input')
      .map((n) => (n as HTMLTextAreaElement).value);
    expect(notes).toEqual(['提取成配置', '改异步']);

    const el = box();
    expect(el.value).not.toContain('"""');
    expect(el.value).not.toContain('提取成配置');
    expect(el.value).toContain('请按以上批注逐项处理。');

    fireEvent.click(screen.getByTestId('composer-packed-clear'));
    expect(screen.queryAllByTestId('text-quote')).toHaveLength(0);
    expect(el.value).toBe('');
  });

  it('在输入框直接粘贴多段带 """...""" 与 >>> 的文本时按成对结构还原到各自引用卡，全局尾注保留在主框', () => {
    mount(null);
    const el = box();
    act(() => {
      fireEvent.paste(el, {
        clipboardData: {
          files: [],
          items: [],
          getData: (type: string) =>
            type === 'text/plain'
              ? '"""\n旧格式片段甲\n"""\n>>> 批注甲\n"""\n旧格式片段乙\n"""\n>>> 批注乙\n\n总控尾注'
              : '',
        },
      });
    });
    expect(screen.getAllByTestId('text-quote')).toHaveLength(2);
    expect(screen.getAllByTestId('text-quote-preview').map((n) => n.textContent)).toEqual([
      '旧格式片段甲',
      '旧格式片段乙',
    ]);
    expect(
      screen.getAllByTestId('pq-note-input').map((n) => (n as HTMLTextAreaElement).value)
    ).toEqual(['批注甲', '批注乙']);
    expect(el.value).toBe('总控尾注');
  });
});

describe('暂存双向草稿同步与非轨兜底胶囊', () => {
  it('同一 sourceMarkId 重复填入去重不叠加，且 removeQuoteByMarkId 可精准移出草稿', () => {
    const onQuotesChange = vi.fn<(items: ComposerQuoteItem[]) => void>();
    const view = render(
      <Composer
        sessionId={SID}
        family="claude-code"
        quote={null}
        onQuotesChange={onQuotesChange}
        onSent={NOOP}
      />
    );
    view.rerender(
      <Composer
        sessionId={SID}
        family="claude-code"
        quote={{ text: '关键前提', note: '先确认', sourceMarkId: 'mk-1', at: 1 }}
        onQuotesChange={onQuotesChange}
        onSent={NOOP}
      />
    );
    expect(screen.getAllByTestId('text-quote')).toHaveLength(1);
    expect((screen.getByTestId('pq-note-input') as HTMLTextAreaElement).value).toBe('先确认');
    expect(box().value).toBe('');
    expect(onQuotesChange).toHaveBeenLastCalledWith([
      expect.objectContaining({ text: '关键前提', note: '先确认', sourceMarkId: 'mk-1' }),
    ]);

    // 同一 sourceMarkId 再次触发不重复追加
    view.rerender(
      <Composer
        sessionId={SID}
        family="claude-code"
        quote={{ text: '关键前提', note: '先确认', sourceMarkId: 'mk-1', at: 2 }}
        onQuotesChange={onQuotesChange}
        onSent={NOOP}
      />
    );
    expect(screen.getAllByTestId('text-quote')).toHaveLength(1);

    // 外部命令按 markId 移出草稿
    view.rerender(
      <Composer
        sessionId={SID}
        family="claude-code"
        quote={{ text: '关键前提', note: '先确认', sourceMarkId: 'mk-1', at: 2 }}
        removeQuoteByMarkId={{ markId: 'mk-1', note: '先确认', at: 1 }}
        onQuotesChange={onQuotesChange}
        onSent={NOOP}
      />
    );
    expect(screen.queryAllByTestId('text-quote')).toHaveLength(0);
    expect(box().value).toBe('');
    expect(onQuotesChange).toHaveBeenLastCalledWith([]);
  });

  it('showStackPill 为真且 stackCount > 0 时渲染「暂存 N」兜底胶囊并触发汇总回调', () => {
    const onOpenStackSummary = vi.fn();
    const view = render(
      <Composer
        sessionId={SID}
        family="claude-code"
        stackCount={3}
        showStackPill
        onOpenStackSummary={onOpenStackSummary}
        onSent={NOOP}
      />
    );
    const pill = screen.getByTestId('composer-stack-pill');
    expect(pill.textContent).toContain('3');
    expect(pill.querySelector('.csp-dot')).not.toBeNull();
    expect(pill.querySelector('.csp-cnt')?.textContent).toBe('3');
    expect(pill.querySelector('.dot')).toBeNull();
    expect(pill.querySelector('.n')).toBeNull();
    fireEvent.click(pill);
    expect(onOpenStackSummary).toHaveBeenCalledTimes(1);

    view.rerender(
      <Composer
        sessionId={SID}
        family="claude-code"
        stackCount={3}
        showStackPill={false}
        onOpenStackSummary={onOpenStackSummary}
        onSent={NOOP}
      />
    );
    expect(screen.queryByTestId('composer-stack-pill')).toBeNull();
  });

  it('showStackPill 为真且无暂存仅有 Quote 时渲染蓝调「已引用 N」兜底胶囊并触发汇总回调', () => {
    const onOpenStackSummary = vi.fn();
    render(
      <Composer
        sessionId={SID}
        family="claude-code"
        stackCount={0}
        quoteCount={2}
        showStackPill
        onOpenStackSummary={onOpenStackSummary}
        onSent={NOOP}
      />
    );
    const pill = screen.getByTestId('composer-quote-pill');
    expect(pill.className).toContain('is-quote');
    expect(pill.textContent).toContain('已引用');
    expect(pill.textContent).toContain('2');
    fireEvent.click(pill);
    expect(onOpenStackSummary).toHaveBeenCalledTimes(1);
  });
});

describe('成对引用—批注卡交互、交错序列化发送与失败退回', () => {
  it('支持单条默认展开批注、单卡原地折叠预览与多卡托盘收起/展开/清空', () => {
    const view = mount(null);
    view.rerender(
      <Composer sessionId={SID} family="claude-code" quote={{ text: '第一段引文', at: 1 }} onSent={NOOP} />
    );
    // 单条引用默认直接展开批注输入区且聚焦在卡片内，无需额外点「+ 批注」
    expect(screen.queryByTestId('pq-expand-note-btn')).toBeNull();
    const firstNote = screen.getByTestId('pq-note-input') as HTMLTextAreaElement;
    expect(document.activeElement).toBe(firstNote);
    fireEvent.change(firstNote, { target: { value: '给第一段的批注' } });

    // 追加第二条引用，进入多卡托盘态且自动聚焦第二条批注框
    view.rerender(
      <Composer sessionId={SID} family="claude-code" quote={{ text: '第二段引文', at: 2 }} onSent={NOOP} />
    );
    const noteInputs = screen.getAllByTestId('pq-note-input') as HTMLTextAreaElement[];
    expect(noteInputs).toHaveLength(2);
    expect(noteInputs[0].value).toBe('给第一段的批注');
    expect(document.activeElement).toBe(noteInputs[1]);
    fireEvent.change(noteInputs[1], { target: { value: '给第二段的批注' } });

    // 折叠第一张卡片，显示内嵌批注预览胶囊
    const foldBtns = screen.getAllByTestId('pq-card-fold');
    fireEvent.click(foldBtns[0]);
    expect(screen.getByTestId('pq-fold-preview').textContent).toContain('给第一段的批注');
    expect(screen.getAllByTestId('pq-note-input')).toHaveLength(1);

    // 收起整个托盘后再展开，两张卡片与批注完整保留
    fireEvent.click(screen.getByTestId('pq-tray-toggle'));
    expect(screen.queryAllByTestId('text-quote')).toHaveLength(0);
    expect(screen.getByTestId('paired-quotes-tray').className).toContain('is-collapsed');

    fireEvent.click(screen.getByTestId('pq-tray-toggle'));
    expect(screen.getAllByTestId('text-quote')).toHaveLength(2);

    // 清空全部引用
    fireEvent.click(screen.getByTestId('pq-clear-all'));
    expect(screen.queryAllByTestId('text-quote')).toHaveLength(0);
  });

  it('Next Task 入队按交错格式序列化，入队失败时完整还原成对卡片与各自批注', async () => {
    const onEnqueue = vi.fn().mockRejectedValueOnce(new Error('queue full'));
    const view = render(
      <Composer
        sessionId={SID}
        family="claude-code"
        running
        onEnqueue={onEnqueue}
        onSent={NOOP}
      />
    );
    view.rerender(
      <Composer
        sessionId={SID}
        family="claude-code"
        running
        quote={{ text: '引用一', at: 1 }}
        onEnqueue={onEnqueue}
        onSent={NOOP}
      />
    );
    view.rerender(
      <Composer
        sessionId={SID}
        family="claude-code"
        running
        quote={{ text: '引用二', at: 2 }}
        onEnqueue={onEnqueue}
        onSent={NOOP}
      />
    );

    const notes = screen.getAllByTestId('pq-note-input') as HTMLTextAreaElement[];
    fireEvent.change(notes[0], { target: { value: '批注一' } });
    fireEvent.change(notes[1], { target: { value: '批注二' } });
    fireEvent.change(box(), { target: { value: '总控补充' } });

    await act(async () => {
      fireEvent.click(screen.getByTestId('composer-send'));
    });

    expect(onEnqueue).toHaveBeenCalledTimes(1);
    expect(onEnqueue.mock.calls[0][0]).toBe(
      '"""\n引用一\n"""\n>>> 批注一\n"""\n引用二\n"""\n>>> 批注二\n\n总控补充'
    );

    // 入队失败后应完整还原两张成对引用卡及其专属批注，加上主框总控补充
    const restoredNotes = screen
      .getAllByTestId('pq-note-input')
      .map((n) => (n as HTMLTextAreaElement).value);
    expect(restoredNotes).toEqual(['批注一', '批注二']);
    expect(box().value).toBe('总控补充');
  });

  it('正常发送按交错格式提交，发送失败退回输入框时完整还原成对卡片与各自批注', async () => {
    const fetchSpy = vi
      .spyOn(globalThis, 'fetch')
      .mockResolvedValueOnce(
        new Response(JSON.stringify({ detail: 'network blip' }), {
          status: 500,
          headers: { 'Content-Type': 'application/json' },
        })
      );

    try {
      const view = mount(null);
      view.rerender(
        <Composer sessionId={SID} family="claude-code" quote={{ text: '句子A', at: 1 }} onSent={NOOP} />
      );
      view.rerender(
        <Composer sessionId={SID} family="claude-code" quote={{ text: '句子B', at: 2 }} onSent={NOOP} />
      );
      const notes = screen.getAllByTestId('pq-note-input') as HTMLTextAreaElement[];
      fireEvent.change(notes[0], { target: { value: '回应A' } });
      fireEvent.change(notes[1], { target: { value: '回应B' } });
      fireEvent.change(box(), { target: { value: '全局备注' } });

      // 在卡片批注框内按 Cmd+Enter 直接触发发送
      await act(async () => {
        fireEvent.keyDown(notes[1], { key: 'Enter', metaKey: true });
      });

      expect(fetchSpy).toHaveBeenCalledTimes(1);
      const body = JSON.parse(String(fetchSpy.mock.calls[0][1]?.body ?? '{}')) as { text?: string };
      expect(body.text).toBe('"""\n句子A\n"""\n>>> 回应A\n"""\n句子B\n"""\n>>> 回应B\n\n全局备注');

      // 发送失败退回输入框后，两张卡片及其专属批注与主框正文全部原样恢复
      const restoredNotes = screen
        .getAllByTestId('pq-note-input')
        .map((n) => (n as HTMLTextAreaElement).value);
      expect(restoredNotes).toEqual(['回应A', '回应B']);
      expect(box().value).toBe('全局备注');
    } finally {
      fetchSpy.mockRestore();
    }
  });
});
