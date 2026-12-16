import { beforeAll, describe, expect, it } from 'vitest';
import { fireEvent, render, screen } from '@testing-library/react';
import i18n from '@/i18n';
import {
  extractPairedQuotesFromText,
  parseTextQuoteBlocks,
  serializeQuotesWithPrompt,
  stripTextQuoteBlocks,
} from '@/utils/textQuoteBlocks';
import { cleanGoalText, extractGoalSummary } from '@/utils/goalAnchor';
import RecordCard from '../RecordCard';
import SessionLaunchPanel from '../SessionLaunchPanel';
import type { WorkbenchRecord } from '@/hooks/useWorkbenchRecords';

beforeAll(async () => {
  await i18n.changeLanguage('zh');
});

describe('textQuoteBlocks 解析、序列化与剥离', () => {
  it('serializeQuotesWithPrompt 生成标准 """...""" + >>> 格式，兼容空提问与多条引用', () => {
    const serialized = serializeQuotesWithPrompt(
      [
        { id: 'q1', text: '第一段引用内容' },
        { id: 'q2', text: '第二段引用内容\n含第二行' },
      ],
      '请对比这两段逻辑'
    );
    expect(serialized).toBe(
      '"""\n第一段引用内容\n"""\n"""\n第二段引用内容\n含第二行\n"""\n>>> 请对比这两段逻辑'
    );

    const parsed = parseTextQuoteBlocks(serialized);
    expect(parsed.hasQuotes).toBe(true);
    expect(parsed.quotes).toHaveLength(2);
    expect(parsed.quotes[0].text).toBe('第一段引用内容');
    expect(parsed.quotes[1].text).toBe('第二段引用内容\n含第二行');
    expect(parsed.quotes[1].lineCount).toBe(2);
    expect(parsed.userPrompt).toBe('请对比这两段逻辑');
    expect(stripTextQuoteBlocks(serialized)).toBe('请对比这两段逻辑');
  });

  it('跳过 Markdown 代码围栏内部的 Python docstring 三引号，不误判为引用块', () => {
    const codeMsg = [
      '请检查这段 Python 代码：',
      '```python',
      'def foo():',
      '"""',
      '这是函数文档字符串',
      '"""',
      '    return 42',
      '```',
    ].join('\n');
    const parsed = parseTextQuoteBlocks(codeMsg);
    expect(parsed.hasQuotes).toBe(false);
    expect(parsed.quotes).toHaveLength(0);
    expect(stripTextQuoteBlocks(codeMsg)).toBe(codeMsg);
  });

  it('兼容历史消息中多段交替的 """ 引用块与 >>> 跟评', () => {
    const legacy = [
      '先说背景',
      '"""',
      '历史引用甲',
      '"""',
      '>>> 针对甲的补充',
      '"""',
      '历史引用乙',
      '"""',
      '>>> 针对乙的结论',
    ].join('\n');
    const parsed = parseTextQuoteBlocks(legacy);
    expect(parsed.hasQuotes).toBe(true);
    expect(parsed.quotes.map((q) => q.text)).toEqual(['历史引用甲', '历史引用乙']);
    expect(parsed.userPrompt).toBe('先说背景\n\n针对甲的补充\n\n针对乙的结论');
  });

  it('cleanGoalText 与 extractGoalSummary 自动剥离引用源码，只保留用户真实目标', () => {
    const raw = '"""\n一大段被引用的历史日志或文档内容\n第二行引用\n"""\n>>> 请把这段引用渲染成特定样式';
    expect(cleanGoalText(raw)).toBe('请把这段引用渲染成特定样式');
    expect(extractGoalSummary(raw)).toBe('请把这段引用渲染成特定样式');
  });

  it('serializeQuotesWithPrompt 在存在卡片专属批注时按交错成对格式输出，并保留全局补充指令', () => {
    const serialized = serializeQuotesWithPrompt(
      [
        { id: 'q1', text: '新配方名：确认采用 lenovo_sprint_tracker？', note: '可以。' },
        { id: 'q2', text: '新表接入范围：默认只开启主表 Story List？', note: '只包括主表 Story List。' },
        { id: 'q3', text: '仅作背景参考的片段' },
      ],
      '按以上逐项修改后给我看结果。'
    );
    expect(serialized).toBe(
      [
        '"""',
        '新配方名：确认采用 lenovo_sprint_tracker？',
        '"""',
        '>>> 可以。',
        '"""',
        '新表接入范围：默认只开启主表 Story List？',
        '"""',
        '>>> 只包括主表 Story List。',
        '"""',
        '仅作背景参考的片段',
        '"""',
        '',
        '按以上逐项修改后给我看结果。',
      ].join('\n')
    );

    const extracted = extractPairedQuotesFromText(serialized);
    expect(extracted.hasQuotes).toBe(true);
    expect(extracted.quotes).toEqual([
      { text: '新配方名：确认采用 lenovo_sprint_tracker？', note: '可以。' },
      { text: '新表接入范围：默认只开启主表 Story List？', note: '只包括主表 Story List。' },
      { text: '仅作背景参考的片段' },
    ]);
    expect(extracted.summary).toBe('按以上逐项修改后给我看结果。');
  });

  it('serializeQuotesWithPrompt 对批注内空行与裸三引号做防护，解析后无错位', () => {
    const serialized = serializeQuotesWithPrompt(
      [
        { id: 'q1', text: '原始段落', note: '第一段意见\n\n第二段意见\n"""' },
      ],
      '总控补充'
    );
    const extracted = extractPairedQuotesFromText(serialized);
    expect(extracted.quotes).toHaveLength(1);
    expect(extracted.quotes[0].text).toBe('原始段落');
    expect(extracted.quotes[0].note).toContain('第一段意见');
    expect(extracted.quotes[0].note).toContain('第二段意见');
    expect(extracted.summary).toBe('总控补充');
  });

  it('extractPairedQuotesFromText 精准还原文档批注打包的多条成对引用、sourceFile 与全局头尾', () => {
    const packed = [
      '【文档批注汇总】（已关联存档：~/.frago/sessions/s1/file-annotations.json）',
      '',
      '1. `~/a.py:L1-L2`',
      '"""',
      'x = 1',
      'y = 2',
      '"""',
      '>>> 提取成配置',
      '',
      '2. `~/b.py:L10`',
      '"""',
      'foo()',
      '"""',
      '>>> 改成异步调用',
      '',
      '请按以上批注逐项处理。',
    ].join('\n');

    const extracted = extractPairedQuotesFromText(packed);
    expect(extracted.hasQuotes).toBe(true);
    expect(extracted.quotes).toEqual([
      { text: 'x = 1\ny = 2', note: '提取成配置', sourceFile: '~/a.py:L1-L2' },
      { text: 'foo()', note: '改成异步调用', sourceFile: '~/b.py:L10' },
    ]);
    expect(extracted.summary).toBe(
      '【文档批注汇总】（已关联存档：~/.frago/sessions/s1/file-annotations.json）\n\n请按以上批注逐项处理。'
    );
  });

  it('extractPairedQuotesFromText 兼容历史旧堆叠格式（多条连续引用 + 尾部单段 >>> 正文）', () => {
    const legacyStacked = '"""\n引用甲\n"""\n"""\n引用乙\n"""\n>>> 统一对比这两段';
    const extracted = extractPairedQuotesFromText(legacyStacked);
    expect(extracted.hasQuotes).toBe(true);
    expect(extracted.quotes).toEqual([{ text: '引用甲' }, { text: '引用乙' }]);
    expect(extracted.summary).toBe('统一对比这两段');
  });
});

describe('会话消息与首屏过渡面板中的 Quote 卡片渲染', () => {
  it('RecordCard UserSay 将 """...""" + >>> 渲染为复用 wb-ctx-focus-card / wb-ctx-focus-quote 契约的引用卡片，超 3 行可展开/收起', () => {
    const longQuote = ['第一行引用', '第二行引用', '第三行引用', '第四行超出默认折叠阈值'].join('\n');
    const rec: WorkbenchRecord = {
      id: 'rec-user-quote',
      session_id: 'sid-1',
      group_id: null,
      seq: 1,
      ts: Date.now(),
      kind: 'user.say',
      agent_path: [],
      payload: {
        text: `"""\n${longQuote}\n"""\n>>> 请按现有相似样式渲染`,
      },
      raw_available: false,
    };

    render(<RecordCard record={rec} sessionId="sid-1" />);

    const card = screen.getByTestId('session-quote-card');
    expect(card.className).toContain('wb-ctx-focus-card');
    const quoteBody = screen.getByTestId('session-quote-body');
    expect(quoteBody.className).toContain('wb-ctx-focus-quote');
    // 默认折叠（超过 3 行）
    expect(quoteBody.firstElementChild?.className).toContain('line-clamp-3');

    // 点击展开全文
    const toggle = screen.getByTestId('session-quote-toggle');
    fireEvent.click(toggle);
    expect(quoteBody.firstElementChild?.className).not.toContain('line-clamp-3');

    // 用户实际提问在卡片下方独立展示，不含裸 """ 或 >>>
    expect(screen.getByText('请按现有相似样式渲染')).toBeTruthy();
    expect(document.body.textContent).not.toContain('"""');
    expect(document.body.textContent).not.toContain('>>>');
  });

  it('SessionLaunchPanel 首屏过渡气泡同样将 Quote 渲染为结构化引用卡片', () => {
    render(
      <SessionLaunchPanel
        launch={{
          handle: 'h-1',
          sessionId: null,
          agentName: 'Claude Code',
          cwd: '/Users/frago/Repos/frago',
          text: '"""\n首屏引用的段落\n"""\n>>> 开启新会话分析这段话',
          phase: 'claiming',
          at: Date.now(),
          error: null,
        }}
        onDismiss={() => {}}
      />
    );

    expect(screen.getByTestId('session-quote-card').className).toContain('wb-ctx-focus-card');
    expect(screen.getByTestId('session-quote-body').textContent).toBe('首屏引用的段落');
    expect(screen.getByText('开启新会话分析这段话')).toBeTruthy();
  });

  it('RecordCard UserSay 将成对交错消息渲染为一体化双层成对卡与底部总控指令分区', () => {
    const pairedPayload = [
      '"""',
      '引用原文一',
      '"""',
      '>>> 对应批注一',
      '"""',
      '引用原文二',
      '"""',
      '>>> 对应批注二',
      '',
      '整体按这两个结论推进。',
    ].join('\n');
    const rec: WorkbenchRecord = {
      id: 'rec-user-paired',
      session_id: 'sid-1',
      group_id: null,
      seq: 2,
      ts: Date.now(),
      kind: 'user.say',
      agent_path: [],
      payload: { text: pairedPayload },
      raw_available: false,
    };

    render(<RecordCard record={rec} sessionId="sid-1" />);

    const pairs = screen.getAllByTestId('paired-msg-pair');
    expect(pairs).toHaveLength(2);
    const notes = screen.getAllByTestId('paired-msg-note');
    expect(notes.map((n) => n.textContent)).toEqual(['↳对应批注一', '↳对应批注二']);
    const summary = screen.getByTestId('paired-msg-summary');
    expect(summary.textContent).toContain('总控指令');
    expect(summary.textContent).toContain('整体按这两个结论推进。');
  });

  it('RecordCard UserSay 向后兼容历史旧堆叠消息，不把尾部整段正文误绑进最后一条引文卡', () => {
    const legacyStacked = '"""\n旧引用一\n"""\n"""\n旧引用二\n"""\n>>> 历史整段提问';
    const rec: WorkbenchRecord = {
      id: 'rec-user-legacy-stacked',
      session_id: 'sid-1',
      group_id: null,
      seq: 3,
      ts: Date.now(),
      kind: 'user.say',
      agent_path: [],
      payload: { text: legacyStacked },
      raw_available: false,
    };

    render(<RecordCard record={rec} sessionId="sid-1" />);

    expect(screen.getAllByTestId('paired-msg-pair')).toHaveLength(2);
    expect(screen.queryAllByTestId('paired-msg-note')).toHaveLength(0);
    expect(screen.getByText('历史整段提问')).toBeTruthy();
  });
});
