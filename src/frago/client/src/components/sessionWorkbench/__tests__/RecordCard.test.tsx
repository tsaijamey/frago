/**
 * RecordCard 的组件测试。
 *
 * 四件事必须守住：
 *
 * 1. 十五种形态各能渲染，一种都不许崩——崩一种，那一类记录在界面上就等于没发生过。
 * 2. 报错卡不含任何取原文入口。服务端拦一道（恒 403），界面拦一道，两道都要有。
 * 3. 全域禁令：渲染结果里搜不到百分比、搜不到 X 比 Y 计数、没有进度条元素。
 * 4. 分组编号一个字都不露给人看。
 */

import { beforeAll, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen } from '@testing-library/react';
import RecordCard, {
  KIND_GROUP,
  RecordStreamActionsContext,
  formatBytes,
  formatDateTime,
  formatDuration,
} from '../RecordCard';
import { talkView, withQueueOutcomes, withTurnDecisionCards } from '../RecordStream';
import { RECORD_KINDS, type RecordKind, type WorkbenchRecord } from '@/hooks/useWorkbenchRecords';
import i18n from '@/i18n';
import { DEMOS, wrap } from '@/utils/__tests__/decisionDemos';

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

/** 每种形态一份贴近真实数据的载荷。字段名与两家翻译层的产出逐字对齐。 */
const PAYLOADS: Record<RecordKind, Record<string, unknown>> = {
  'user.say': {
    text: '把会话工作台做成 React 页面',
    images: [{ media_type: 'image/png', bytes: 2048 }],
    input_mode: 'keyboard',
    is_tool_result: false,
  },
  'agent.say': { text: '已经把三栏挂进导航了。', model: 'claude-opus-5' },
  'agent.think': { text: '先确认接口返回的形状，再决定卡片怎么分组。', model: 'claude-opus-5' },
  'context.inject': {
    channel: 'engine',
    label: '引擎注入',
    body: '当前工作目录已切换。',
    exit_code: 0,
    unrecognized: false,
  },
  'tool.call': {
    call_id: 'toolu_abc',
    tool_name: 'Bash',
    tool_family: 'shell',
    args: { command: 'pnpm build', description: '跑一次构建' },
    args_unparsed: null,
  },
  'tool.result': {
    call_id: 'toolu_abc',
    tool_name: 'Bash',
    status: 'ok',
    body: 'built in two seconds',
    body_kind: 'text',
    truncation: 'none',
    truncation_ref: null,
    duration_ms: 2190,
  },
  'subagent.dispatch': {
    call_id: 'toolu_sub',
    agent_ref: 'agent-x',
    agent_type: 'Explore',
    description: '找出会话页的组件划分',
    prompt: '读一遍 claudeSessions 目录',
    status: 'completed',
    stats: { total_tokens: 8421, total_tool_use_count: 7, total_duration_ms: 41000 },
    content: '组件按列表与详情两栏切分。',
    trace_available: true,
  },
  'media.attach': {
    media_type: 'file',
    ref: '/Users/frago/Repos/frago/README.md',
    display_name: 'README.md',
    bytes: 5120,
    attachment_type: 'file',
  },
  'todo.snapshot': {
    source: 'agent-write',
    item_count: 3,
    items: [
      { content: '挂进导航', status: 'completed' },
      { content: '接中栏真数据', status: 'in_progress' },
      { content: '补组件测试', status: 'pending' },
    ],
  },
  'permission.outcome': {
    call_id: 'toolu_abc',
    tool_name: 'Bash',
    decision: 'denied',
    reason: '这条命令不在放行清单里',
    mode: 'default',
  },
  error: {
    scope: 'api',
    code: 'APIError:529',
    message: '上游暂时不可用',
  },
  interrupt: {
    target: 'msg_abc',
    phase: 'tool',
    text: '你在工具跑到一半时按了停止',
    source: 'message-error',
  },
  'context.compact': {
    trigger: 'auto',
    tokens_before: 152000,
    tokens_after: 24000,
    summary_text: '此前讨论了统一记录类型的十五种形态。',
    bridge_from: null,
  },
  'session.state': { field: 'model', from: 'claude-sonnet-5', to: 'claude-opus-5' },
  'call.envelope': {
    channel: 'step-marker',
    label: 'finish',
    phase: 'finish',
    snapshot: 'snap_abc',
    step_start_count: 2,
    step_finish_count: 2,
    paired: true,
    finish_reason: 'stop',
    tokens: { input: 1200, output: 340 },
    cost: 0.02,
    duration_ms: 8300,
    message_count: 6,
  },
  'usage.tick': {
    context_tokens: 179064,
    context_window: null,
    turn_tokens: 181841,
    total_tokens: 2193569,
    breakdown: { input: 2, output: 538, cache_creation: 1052, cache_read: 180249 },
    model: 'claude-opus-5',
  },
};

function makeRecord(kind: RecordKind, overrides: Partial<WorkbenchRecord> = {}): WorkbenchRecord {
  return {
    id: `rec-${kind}`,
    session_id: SID,
    group_id: kind === 'user.say' ? null : 'msg_0193abcdef0123456789abcdef012345',
    seq: 0,
    ts: 1_753_800_000_000,
    kind,
    agent_path: [],
    payload: PAYLOADS[kind],
    raw_available: kind !== 'error',
    ...overrides,
  };
}

describe('RecordCard 的十六种形态', () => {
  it('形态清单恰好十六种，且分组穷尽不重叠', () => {
    expect(RECORD_KINDS).toHaveLength(16);
    expect(new Set(RECORD_KINDS).size).toBe(16);
    expect(Object.keys(KIND_GROUP).sort()).toEqual([...RECORD_KINDS].sort());
    const counts = { text: 0, tool: 0, system: 0 };
    for (const kind of RECORD_KINDS) counts[KIND_GROUP[kind]] += 1;
    expect(counts).toEqual({ text: 4, tool: 6, system: 6 });
  });

  it.each(RECORD_KINDS)('%s 能渲染，且标出自己的形态', (kind) => {
    const { container } = render(<RecordCard record={makeRecord(kind)} sessionId={SID} />);
    const node = container.querySelector(`[data-kind="${kind}"]`);
    expect(node).not.toBeNull();
    expect(node?.getAttribute('data-group')).toBe(KIND_GROUP[kind]);
  });

  it('载荷为空时照样渲染，不崩（空 agent.think 静默隐藏）', () => {
    for (const kind of RECORD_KINDS) {
      const { container } = render(
        <RecordCard record={makeRecord(kind, { payload: {} })} sessionId={SID} />
      );
      if (kind === 'agent.think') {
        expect(container.querySelector('[data-kind="agent.think"]')).toBeNull();
      } else {
        expect(container.querySelector(`[data-kind="${kind}"]`)).not.toBeNull();
      }
    }
  });
});

describe('插话队列里还在排的那一行', () => {
  const IMAGE_MARKER = '[附带图片，请用读文件的工具逐一打开查看]:';
  const UPLOADED = '/Users/frago/.frago/webui_uploads/abc-123/def-456.png';

  function queuedInput(content: string, queue_state: string): WorkbenchRecord {
    return makeRecord('session.state', {
      payload: {
        field: 'queue-operation',
        pointer: true,
        operation: 'enqueue',
        content,
        queue_state,
      },
    });
  }

  it('正文里的图片段拆成缩略图，不把路径摆给人看', () => {
    const { container } = render(
      <RecordCard
        record={queuedInput(`看看这个\n\n${IMAGE_MARKER}\n${UPLOADED}`, 'pending')}
        sessionId={SID}
      />
    );
    expect(container.textContent).not.toContain(IMAGE_MARKER);
    expect(container.textContent).not.toContain('def-456.png');
    expect(screen.getByText('看看这个')).not.toBeNull();
    const img = container.querySelector(
      '[data-testid="attached-image"] img'
    ) as HTMLImageElement | null;
    expect(img?.getAttribute('src')).toBe('/api/workbench/uploads/abc-123/def-456.png');
  });

  it('已经并入或发出的那一行只是记账，正文里不再露图片路径', () => {
    const { container } = render(
      <RecordCard
        record={queuedInput(`看看这个\n\n${IMAGE_MARKER}\n${UPLOADED}`, 'absorbed')}
        sessionId={SID}
      />
    );
    expect(container.textContent).not.toContain(IMAGE_MARKER);
    expect(container.textContent).not.toContain('def-456.png');
    expect(container.querySelector('[data-testid="attached-images"]')).toBeNull();
  });
});

describe('点名了 skill 的那句话', () => {
  // 与服务端 `frago.skills.skill_prompt.skill_block` 拼出来的形状一致。
  const BLOCK =
    '<must-use-skill name="git-push" path="/Users/x/.frago/skills/git-push/SKILL.md">\n' +
    '先完整读完下面的 skill 正文\nskill 文档：/Users/x/.frago/skills/git-push/SKILL.md\n---\n' +
    '# Git 智能提交推送\n按功能分组提交\n</must-use-skill>';

  it('人发言卡只把 skill 画成引用，正文一个字不摆', () => {
    const { container } = render(
      <RecordCard
        record={makeRecord('user.say', { payload: { text: `${BLOCK}\n\n帮我提交` } })}
        sessionId={SID}
      />
    );
    expect(screen.getByTestId('skill-quote').textContent).toContain('/git-push');
    expect(screen.getByText('帮我提交')).not.toBeNull();
    expect(container.textContent).not.toContain('按功能分组提交');
    expect(container.textContent).not.toContain('must-use-skill');
  });

  it('只点名不写字：只有那枚引用', () => {
    const { container } = render(
      <RecordCard record={makeRecord('user.say', { payload: { text: BLOCK } })} sessionId={SID} />
    );
    expect(screen.getAllByTestId('skill-quote')).toHaveLength(1);
    expect(container.textContent).not.toContain('SKILL.md');
  });

  it('插话卡与排队行同样只摆引用', () => {
    const inject = makeRecord('context.inject', {
      payload: { channel: 'queued_command', body: `${BLOCK}\n\n顺便推送`, queue_state: 'absorbed' },
    });
    const queued = makeRecord('session.state', {
      payload: {
        field: 'queue-operation',
        operation: 'enqueue',
        content: `${BLOCK}\n\n顺便推送`,
        queue_state: 'pending',
      },
    });
    for (const record of [inject, queued]) {
      const { container, unmount } = render(<RecordCard record={record} sessionId={SID} />);
      expect(screen.getByTestId('skill-quote').getAttribute('data-skill')).toBe('git-push');
      expect(container.textContent).not.toContain('按功能分组提交');
      unmount();
    }
  });
});

describe('挂载了 <frago-employee> 语境块的那句话', () => {
  const EMP_BLOCK =
    '<frago-employee id="stock" title="Stock 投研与策略专员" kernel="claude">\n' +
    '【员工身份与工作范畴】\n' +
    '岗位：Stock 投研与策略专员（id: stock）\n' +
    '职责：专门负责股票与 ETF 全场景投研工作\n' +
    '</frago-employee>';

  it('人发言卡把 <frago-employee> 渲染成消息上方的员工卡片，内部正文一个字不摆', () => {
    const { container } = render(
      <RecordCard
        record={makeRecord('user.say', {
          payload: { text: `${EMP_BLOCK}\n\n评估 159518 明天可能的走势` },
        })}
        sessionId={SID}
      />
    );
    const quote = screen.getByTestId('employee-quote');
    expect(quote.getAttribute('data-employee')).toBe('stock');
    expect(quote.textContent).toContain('@stock');
    expect(quote.textContent).toContain('Stock 投研与策略专员');
    expect(screen.getByText('评估 159518 明天可能的走势')).not.toBeNull();
    expect(container.textContent).not.toContain('【员工身份与工作范畴】');
    expect(container.textContent).not.toContain('frago-employee');
  });

  it('插话卡与排队行同样把 <frago-employee> 渲染成员工卡片', () => {
    const inject = makeRecord('context.inject', {
      payload: {
        channel: 'queued_command',
        body: `${EMP_BLOCK}\n\n补充看看 603198`,
        queue_state: 'absorbed',
      },
    });
    const queued = makeRecord('session.state', {
      payload: {
        field: 'queue-operation',
        operation: 'enqueue',
        content: `${EMP_BLOCK}\n\n补充看看 603198`,
        queue_state: 'pending',
      },
    });
    for (const record of [inject, queued]) {
      const { container, unmount } = render(<RecordCard record={record} sessionId={SID} />);
      expect(screen.getByTestId('employee-quote').getAttribute('data-employee')).toBe('stock');
      expect(container.textContent).not.toContain('【员工身份与工作范畴】');
      unmount();
    }
  });
});

describe('旁路注入卡', () => {
  function hookRecord(payload: Record<string, unknown> = {}): WorkbenchRecord {
    return makeRecord('context.inject', {
      payload: {
        channel: 'hook',
        source: 'hook',
        hook_event: 'PreToolUse',
        hook_target: 'Bash',
        label: 'PreToolUse:Bash',
        blocks: ['第一条规则', '第二条规则'],
        body: '第一条规则\n\n第二条规则',
        ...payload,
      },
    });
  }

  it('走 sys-capsule 低调胶囊，默认单行摘要、点击展开原文', () => {
    render(<RecordCard record={hookRecord()} sessionId={SID} />);
    const card = screen.getByTestId('hook-inject');
    expect(card.className).toContain('sys-capsule');
    expect(screen.queryByText('第一条规则')).toBeNull();
    fireEvent.click(card.querySelector('button.sys-capsule-hd')!);
    expect(screen.getByText('第一条规则')).toBeTruthy();
    expect(screen.getByText('第二条规则')).toBeTruthy();
  });

  it('说人话，不把 PreToolUse 这种机器名摆给人看', () => {
    render(<RecordCard record={hookRecord()} sessionId={SID} />);
    expect(screen.getByText(/动手之前塞进来的/)).toBeTruthy();
    expect(screen.getByText('Bash')).toBeTruthy();
  });

  it('段界保留：两个 hook 各说一句，跟一个 hook 说很长一句是两回事', () => {
    const { container } = render(<RecordCard record={hookRecord()} sessionId={SID} />);
    expect(screen.getByText('2 段')).toBeTruthy();
    expect(container.querySelector('[data-source="hook"]')).not.toBeNull();
  });

  it('hook 挂了要看得见', () => {
    render(
      <RecordCard
        record={hookRecord({ exit_code: 2, stderr: '起不来', blocks: [], body: '' })}
        sessionId={SID}
      />
    );
    expect(screen.getByText('退出码 2')).toBeTruthy();
    expect(screen.getByText('起不来')).toBeTruthy();
    expect(screen.getByText('这次 hook 一个字都没说')).toBeTruthy();
  });

  it('不是 hook 来的注入照旧走通用那张卡', () => {
    render(
      <RecordCard
        record={makeRecord('context.inject', {
          payload: { channel: 'engine', source: 'engine', label: '引擎注入', body: '正文' },
        })}
        sessionId={SID}
      />
    );
    expect(screen.queryByTestId('hook-inject')).toBeNull();
  });
});

describe('报错卡', () => {
  it('只显示范围、代码、消息三项', () => {
    render(<RecordCard record={makeRecord('error')} sessionId={SID} />);
    expect(screen.getByText('范围')).toBeTruthy();
    expect(screen.getByText('代码')).toBeTruthy();
    expect(screen.getByText('消息')).toBeTruthy();
    expect(screen.getByText('APIError:529')).toBeTruthy();
  });

  it('不给任何取原文入口——按钮一个都没有', () => {
    const { container } = render(<RecordCard record={makeRecord('error')} sessionId={SID} />);
    expect(container.querySelectorAll('button')).toHaveLength(0);
    expect(screen.queryByText('取原文')).toBeNull();
    expect(screen.queryByText(/查看原文/)).toBeNull();
    expect(screen.getByText('原文带登录凭据，不予提供')).toBeTruthy();
  });

  it('code 为 informational 的系统/生命周期通知不渲染红底报错卡且不展示登录凭据脱敏提示', () => {
    const { container } = render(
      <RecordCard
        record={makeRecord('error', {
          payload: {
            scope: 'engine',
            code: 'informational',
            message: '这一场由全域生命周期协调器在 2026-11-18T14:28:10Z 停下：当时没有在跑的一轮。',
          },
        })}
        sessionId={SID}
      />
    );
    const article = container.querySelector('article');
    expect(article?.getAttribute('data-informational')).toBe('true');
    expect(article?.className).not.toContain('bg-accent-error-10');
    expect(screen.getByText('系统提示')).toBeTruthy();
    expect(screen.queryByText('报错')).toBeNull();
    expect(screen.queryByText('原文带登录凭据，不予提供')).toBeNull();
  });

  it('内容完整的工具结果也不挂取原文入口——没被截断就没有别处可取', () => {
    render(<RecordCard record={makeRecord('tool.result')} sessionId={SID} />);
    expect(screen.queryByText('取原文')).toBeNull();
  });

  it('被截断的工具结果才挂取原文入口', () => {
    render(
      <RecordCard
        record={makeRecord('tool.result', {
          payload: { ...PAYLOADS['tool.result'], truncation: 'clipped' },
        })}
        sessionId={SID}
      />
    );
    expect(screen.getByText('取原文')).toBeTruthy();
    expect(screen.getByText('中段内容已永久丢失')).toBeTruthy();
  });
});

describe('全域禁令', () => {
  it('十六种形态全渲染出来，文本里搜不到百分比与 X 比 Y 计数，也没有进度条', () => {
    const { container } = render(
      <>
        {RECORD_KINDS.map((kind) => (
          <RecordCard key={kind} record={makeRecord(kind)} sessionId={SID} />
        ))}
      </>
    );
    const text = container.textContent ?? '';
    expect(text.match(/\d+\s*%/g)).toBeNull();
    expect(text.match(/\d+\s*\/\s*\d+/g)).toBeNull();
    expect(container.querySelectorAll('progress, [role="progressbar"]')).toHaveLength(0);
    expect(text).not.toMatch(/预计|还需|剩余/);
  });

  it('分组编号一个字都不露', () => {
    const { container } = render(
      <>
        {RECORD_KINDS.map((kind) => (
          <RecordCard key={kind} record={makeRecord(kind)} sessionId={SID} />
        ))}
      </>
    );
    expect(container.textContent ?? '').not.toContain('msg_0193abcdef0123456789abcdef012345');
  });
});

describe('已发生的绝对数怎么写', () => {
  it('时长按已经过去的量写，没有分母', () => {
    expect(formatDuration(340)).toBe('340 毫秒');
    expect(formatDuration(2190)).toBe('2.2 秒');
    expect(formatDuration(125_000)).toBe('2 分 5 秒');
    expect(formatDuration(null)).toBe('');
  });

  it('体积按绝对量写', () => {
    expect(formatBytes(512)).toBe('512 字节');
    expect(formatBytes(5120)).toBe('5.0 KB');
    expect(formatBytes(null)).toBe('');
  });
});

describe('思考卡', () => {
  it('正文为空的思考静默隐藏，不渲染任何节点', () => {
    const { container } = render(
      <RecordCard
        record={makeRecord('agent.think', { payload: { text: '   ' } })}
        sessionId={SID}
      />
    );
    expect(container.firstChild).toBeNull();
  });

  it('有正文的思考默认折叠为 .fold-think，点击展开 .fold-think-body', () => {
    const { container } = render(<RecordCard record={makeRecord('agent.think')} sessionId={SID} />);
    const line = screen.getByTestId('think-line');
    expect(line.className).toContain('fold-think');
    expect(container.querySelector('.fold-think-body')).toBeNull();
    fireEvent.click(line.querySelector('button.fold-think-hd')!);
    expect(container.querySelector('.fold-think-body')).toBeTruthy();
  });
});

describe('顶着「你说」出现的那几种机器记事', () => {
  it('斜杠命令把命令摆成徽标，正文只留人打的那段参数', () => {
    const args = '在 webui 添加一个 todo 的添加按钮，用户只需要填描述，剩下的交给 agent';
    render(
      <RecordCard
        record={makeRecord('user.say', {
          payload: { text: args, command: '/goal', input_mode: 'slash-command', images: [] },
        })}
        sessionId={SID}
      />
    );
    expect(screen.getByTestId('user-command').textContent).toBe('/goal');
    expect(screen.getByText(args)).toBeTruthy();
    // 尖括号包装一个字都不许露给人看。
    expect(document.body.textContent).not.toContain('command-args');
  });

  it('参数是一个取值时跟命令连成一句，不拆成两行两种字号', () => {
    // 人打的是 `/model Opus`，一句话。拆开会读成"命令是 /model，然后我说了一句 Opus"。
    render(
      <RecordCard
        record={makeRecord('user.say', {
          payload: { text: 'Opus', command: '/model', input_mode: 'slash-command', images: [] },
        })}
        sessionId={SID}
      />
    );
    expect(screen.getByTestId('user-command').textContent).toBe('/model Opus');
  });

  it('参数是一整段任务书时才拆开，不把它挤进徽标', () => {
    const long = '按分析的结论，完成接口的实现并在本机完成 e2e 测试。';
    render(
      <RecordCard
        record={makeRecord('user.say', {
          payload: { text: long, command: '/goal', input_mode: 'slash-command', images: [] },
        })}
        sessionId={SID}
      />
    );
    expect(screen.getByTestId('user-command').textContent).toBe('/goal');
    expect(screen.getByText(long)).toBeTruthy();
  });

  it('参数带换行就一律拆开，再短也不连排', () => {
    render(
      <RecordCard
        record={makeRecord('user.say', {
          payload: { text: '完成：\n迁移', command: '/goal', input_mode: 'slash-command', images: [] },
        })}
        sessionId={SID}
      />
    );
    expect(screen.getByTestId('user-command').textContent).toBe('/goal');
  });

  it('叹号直跑的命令没有另外的正文，不摆一句「正文为空」', () => {
    render(
      <RecordCard
        record={makeRecord('user.say', {
          payload: { text: '', command: 'uv run frago server restart', input_mode: 'bash-command', images: [] },
        })}
        sessionId={SID}
      />
    );
    expect(screen.getByTestId('user-command').textContent).toBe('uv run frago server restart');
    expect(screen.queryByText('（正文为空）')).toBeNull();
  });

  it('打字是常态，不在卡上标输入方式', () => {
    render(
      <RecordCard
        record={makeRecord('user.say', {
          payload: { text: '把日历挪到底部', input_mode: 'typed', images: [] },
        })}
        sessionId={SID}
      />
    );
    expect(document.body.textContent).not.toContain('typed');
    expect(document.body.textContent).not.toContain('输入方式');
  });

  it('引擎追加在句尾的提醒折起来，不混进人写的那段话', async () => {
    const { container } = render(
      <RecordCard
        record={makeRecord('user.say', {
          payload: {
            text: '把扫描改成只读',
            reminders: ['执行 Python MUST 用 uv run。'],
            images: [],
          },
        })}
        sessionId={SID}
      />
    );
    expect(screen.getByTestId('user-reminders')).toBeTruthy();
    // 折着的时候提醒的正文不在页面上，人读到的就是自己写的那一句。
    expect(container.textContent).not.toContain('uv run');
  });

  it('后台任务通知读作那句摘要，不是一坨任务号', () => {
    render(
      <RecordCard
        record={makeRecord('context.inject', {
          payload: {
            channel: 'task-notification',
            source: 'task-notification',
            label: '后台任务失败',
            body: 'Background command "Render four previews" failed with exit code 143',
            task_status: 'failed',
            task_id: 'brafm2y85',
            output_file: '/tmp/tasks/brafm2y85.output',
          },
        })}
        sessionId={SID}
      />
    );
    expect(screen.getByText('后台任务')).toBeTruthy();
    expect(screen.getByText('失败')).toBeTruthy();
    expect(document.body.textContent).not.toContain('task-notification');
  });

  it('后台任务卡的底色跟着下场走：失败整卡报错红，完成不上色', () => {
    const card = (status: string) =>
      render(
        <RecordCard
          record={makeRecord('context.inject', {
            payload: { channel: 'task-notification', source: 'task-notification', body: 'x', task_status: status },
          })}
          sessionId={SID}
        />
      ).container.querySelector('article')!.className;
    expect(card('failed')).toContain('bg-accent-error-10');
    const done = card('completed');
    expect(done).toContain('bg-bg-card');
    expect(done).not.toMatch(/accent-(error|warning|primary)/);
  });

  it('本机命令的输出走等宽块，默认折起来', () => {
    const { container } = render(
      <RecordCard
        record={makeRecord('context.inject', {
          payload: {
            channel: 'local-command-output',
            source: 'local-command',
            label: '命令输出',
            body: 'Goal set: 在 webui 添加按钮',
            stdout: 'Goal set: 在 webui 添加按钮',
            stderr: '',
          },
        })}
        sessionId={SID}
      />
    );
    expect(screen.getByText('命令输出')).toBeTruthy();
    expect(container.textContent).not.toContain('local-command-stdout');
    expect(container.textContent).not.toContain('Goal set');
  });
});

describe('用量刻度', () => {
  it('它就是一条分隔线，只报上下文水位，数带千分位', () => {
    const { container } = render(
      <RecordCard record={makeRecord('usage.tick')} sessionId={SID} />
    );
    expect(screen.getByTestId('usage-tick-line')).toBeTruthy();
    expect(container.textContent ?? '').toContain('上下文 179,064');
    // 累计是整场一个数，常驻在输入框右下那边；这一行不再重写一遍，也不摆本轮与四项明细，
    // 更没有可展开的折叠入口。
    const text = container.textContent ?? '';
    expect(text).not.toContain('累计');
    expect(text).not.toContain('2,193,569');
    expect(text).not.toContain('181,841');
    expect(container.querySelector('button[aria-expanded]')).toBeNull();
  });

  it('没读到水位时给一个占位，不出空壳', () => {
    const { container } = render(
      <RecordCard
        record={makeRecord('usage.tick', { payload: { context_tokens: null } })}
        sessionId={SID}
      />
    );
    expect(container.textContent ?? '').toContain('上下文 —');
  });
});

describe('时间戳与卡头留白边界', () => {
  it('formatDateTime 同时输出年月日与时分秒', () => {
    const fixedTs = new Date(2026, 9, 31, 14, 50, 18).getTime();
    expect(formatDateTime(fixedTs)).toBe('2026-10-31 14:50:18');
  });

  it('卡头时间右侧不再画分割线、保留弹性占位与上方留白，并在带有 context_tokens 时保留悬浮读数', () => {
    const fixedTs = new Date(2026, 9, 31, 14, 50, 18).getTime();
    const { container } = render(
      <RecordCard
        record={makeRecord('agent.say', {
          ts: fixedTs,
          payload: { text: '你好', model: 'claude-opus-5', context_tokens: 449_320 },
        })}
        sessionId={SID}
      />
    );
    expect(container.textContent).toContain('2026-10-31 14:50:18');
    const head = container.querySelector('header');
    expect(head).toBeTruthy();
    expect(head?.querySelector('span.h-px.bg-border-color')).toBeNull();
    expect(head?.querySelector('span.flex-1')).toBeTruthy();
    expect(screen.queryByTestId('card-head-context')).toBeNull();
    expect(head?.getAttribute('title')).toContain('449,320');
  });
});

describe('agent 回复末尾的「要人拍板」区块', () => {
  const say = (text: string, overrides: Partial<WorkbenchRecord> = {}) =>
    makeRecord('agent.say', { payload: { text, model: 'claude-opus-5' }, ...overrides });

  it('没有区块：照旧按 Markdown 显示', () => {
    render(<RecordCard record={say('测试全过。')} sessionId={SID} />);
    expect(screen.queryByTestId('decision-card')).toBeNull();
    expect(screen.queryByTestId('decision-broken')).toBeNull();
    expect(screen.getByText('测试全过。')).toBeTruthy();
  });

  it('区块有效：正文照常，区块换成卡片', async () => {
    const { container } = render(
      <RecordCard record={say(wrap('测试全过。', DEMOS['single-choice-irreversible']))} sessionId={SID} />
    );
    expect(await screen.findByTestId('decision-card')).toBeTruthy();
    expect(container.textContent).toContain('测试全过。');
    expect(container.textContent).toContain('1.4.111 要发到 PyPI 吗？');
    // 区块原文不再以代码块露出
    expect(container.querySelector('pre')).toBeNull();
  });

  it('区块写坏：照原文显示代码块，下一行写原因', async () => {
    const { container } = render(<RecordCard record={say(wrap('测试全过。', DEMOS.broken))} sessionId={SID} />);
    const reason = await screen.findByTestId('decision-broken');
    expect(reason.textContent).toBe(
      '照原文显示——这个 answer-needed-by-human 区块读不了，没有画成卡片：' +
        'type「approve-irreversible」不在 4 型之内（single-choice, multi-choice, text-answer, choice-and-text）。'
    );
    expect(container.querySelector('pre')?.textContent).toContain('type: approve-irreversible');
    expect(screen.queryByTestId('decision-card')).toBeNull();
  });

  it('子 agent 回复里的区块照普通代码块显示', () => {
    const { container } = render(
      <RecordCard
        record={say(wrap('查完了。', DEMOS['single-choice']), { agent_path: ['toolu_sub'] })}
        sessionId={SID}
      />
    );
    expect(screen.queryByTestId('decision-card')).toBeNull();
    expect(screen.queryByTestId('decision-broken')).toBeNull();
    expect(container.querySelector('pre')?.textContent).toContain('type: single-choice');
  });

  it('frago ask 工具输出（tool.result）直接渲染对应类型的交互卡片', () => {
    const toolBody = JSON.stringify({
      frago_ui_component: 'decision-card',
      component_type: 'single-choice',
      data: {
        type: 'single-choice',
        question: '本次需要执行到哪一步？',
        why: 'SIT 环境已有 98 家真实样本',
        options: [
          {
            key: 'A',
            label: '全量改造 + SIT 验证',
            effect: '改代码、跑单测并同步更新 SIT',
            recommended: true,
            reversible: true,
          },
          {
            key: 'B',
            label: '仅本地改造',
            effect: '只修改本地仓库代码与单测',
            recommended: false,
            reversible: true,
          },
        ],
      },
    });
    const { container } = render(
      <RecordCard
        record={makeRecord('tool.result', {
          payload: {
            tool_name: 'Bash',
            status: 'ok',
            duration_ms: 45,
            body: toolBody,
          },
        })}
        sessionId={SID}
      />
    );
    expect(screen.getByTestId('decision-card')).toBeTruthy();
    expect(container.textContent).toContain('本次需要执行到哪一步？');
    expect(container.textContent).toContain('全量改造 + SIT 验证');
  });

  it('同轮存在收尾 agent.say（Stop 消息）时，frago ask 交互卡挂载在 Stop 消息正文下方，不出现在 Stop 消息之前', () => {
    const toolBody = JSON.stringify({
      frago_ui_component: 'decision-card',
      component_type: 'single-choice',
      data: {
        type: 'single-choice',
        question: '是否按此分组方案提交并推送？',
        options: [
          {
            key: 'A',
            label: '补齐 RELEASE_NOTES 后提交推送',
            effect: '同步更新 RELEASE_NOTES.md 并推送到 origin/main',
            recommended: true,
            reversible: true,
          },
          {
            key: 'B',
            label: '暂不提交',
            effect: '保持当前工作区改动不变',
            recommended: false,
            reversible: true,
          },
        ],
      },
    });
    const turnRecords: WorkbenchRecord[] = [
      makeRecord('user.say', { id: 'u1', seq: 1, payload: { text: 'git push' } }),
      makeRecord('agent.say', {
        id: 'a_pre',
        seq: 2,
        payload: { text: '**查看版本发布说明并生成交互确认卡片。**', model: 'claude-opus-5' },
      }),
      makeRecord('tool.result', {
        id: 't_ask',
        seq: 3,
        payload: { tool_name: 'Bash', status: 'ok', duration_ms: 40, body: toolBody },
      }),
      makeRecord('agent.say', {
        id: 'a_stop',
        seq: 4,
        payload: {
          text: '已完成工作区改动分析，请在下方卡片中选择确认方式。',
          model: 'claude-opus-5',
        },
      }),
    ];

    const resolved = withTurnDecisionCards(turnRecords);
    // tool.result 已移交卡片，不再原位渲染
    expect(resolved[2].payload.ui_component_delegated).toBe(true);
    // 收尾 Stop 消息拿到 ui_component，前置声明不拿
    expect(resolved[1].payload.ui_component).toBeUndefined();
    expect(resolved[3].payload.ui_component).toBe(toolBody);

    // talkView 中不再把 tool.result 插到 Stop 消息之前
    const talk = talkView(turnRecords);
    expect(talk.map((r) => r.id)).toEqual(['u1', 'a_pre', 'a_stop']);

    // 渲染收尾 Stop 消息时，正文在上、交互卡在下
    const { container } = render(<RecordCard record={talk[2]} sessionId={SID} />);
    expect(screen.getByTestId('decision-card')).toBeTruthy();
    const fullText = container.textContent ?? '';
    const stopMsgIdx = fullText.indexOf('请在下方卡片中选择确认方式');
    const cardIdx = fullText.indexOf('是否按此分组方案提交并推送？');
    expect(stopMsgIdx).toBeGreaterThanOrEqual(0);
    expect(cardIdx).toBeGreaterThan(stopMsgIdx);
  });

  it('frago image 工具输出渲染自适应图片网格，支持挂载到 Stop 消息并点击弹出放大浮窗切换', () => {
    const gridBody = JSON.stringify({
      frago_ui_component: 'image-grid',
      component_type: 'image-grid',
      data: {
        type: 'image-grid',
        title: '宣传配图定稿（2 张）',
        images: [
          {
            src: '/api/file?disposition=inline&path=%2FUsers%2Ffrago%2Fpromo-1.png',
            raw: '/Users/frago/promo-1.png',
            name: 'promo-1.png',
            caption: '图 1：本机主视觉海报',
            source: 'local',
          },
          {
            src: 'https://example.com/promo-2.png',
            raw: 'https://example.com/promo-2.png',
            name: 'promo-2.png',
            caption: '图 2：互联网对比样张',
            source: 'remote',
          },
        ],
      },
    });

    const turnRecords: WorkbenchRecord[] = [
      makeRecord('user.say', { id: 'u1', seq: 1, payload: { text: '展示刚才生成的配图' } }),
      makeRecord('tool.result', {
        id: 't_img',
        seq: 2,
        payload: { tool_name: 'Bash', status: 'ok', duration_ms: 30, body: gridBody },
      }),
      makeRecord('agent.say', {
        id: 'a_stop',
        seq: 3,
        payload: {
          text: '两张宣传配图已整理在下方网格中，可点击放大查看。',
          model: 'claude-opus-5',
        },
      }),
    ];

    const talk = talkView(turnRecords);
    expect(talk.map((r) => r.id)).toEqual(['u1', 'a_stop']);

    render(<RecordCard record={talk[1]} sessionId={SID} />);
    expect(screen.getByTestId('image-grid-card')).toBeTruthy();
    const layout = screen.getByTestId('image-grid-layout');
    expect(layout.className).toContain('sm:grid-cols-2');

    const items = screen.getAllByTestId('image-grid-item');
    expect(items).toHaveLength(2);

    // 点击第一张图弹出放大浮窗
    fireEvent.click(items[0]);
    expect(screen.getByTestId('image-grid-viewer')).toBeTruthy();
    expect(
      (screen.getByTestId('image-grid-viewer-img') as HTMLImageElement).getAttribute('src')
    ).toContain('/api/file?disposition=inline&path=%2FUsers%2Ffrago%2Fpromo-1.png');

    // 点击下一张切换到互联网图片
    fireEvent.click(screen.getByTestId('image-grid-next'));
    expect(
      (screen.getByTestId('image-grid-viewer-img') as HTMLImageElement).getAttribute('src')
    ).toBe('https://example.com/promo-2.png');

    // 关闭浮窗
    fireEvent.click(screen.getByTestId('image-grid-close'));
    expect(screen.queryByTestId('image-grid-viewer')).toBeNull();
  });

  it('当工具已挂载 image-grid 且收尾消息正文又手抄一遍 frago-app 代码块时，只渲染一张卡片且正文不残留代码块', () => {
    const gridBody = JSON.stringify({
      frago_ui_component: 'image-grid',
      component_type: 'image-grid',
      data: {
        type: 'image-grid',
        title: 'Timeline 底部会话条遮挡修复前后对比',
        columns: 2,
        images: [
          {
            src: '/api/file?disposition=inline&path=%2Ftmp%2Fbefore.png',
            raw: '/tmp/before.png',
            name: 'before.png',
            caption: '修复前',
            source: 'local',
          },
          {
            src: '/api/file?disposition=inline&path=%2Ftmp%2Fafter.png',
            raw: '/tmp/after.png',
            name: 'after.png',
            caption: '修复后',
            source: 'local',
          },
        ],
      },
    });

    const turnRecords: WorkbenchRecord[] = [
      makeRecord('user.say', { id: 'u1', seq: 1, payload: { text: '检查底部遮挡' } }),
      makeRecord('tool.result', {
        id: 't_img',
        seq: 2,
        payload: { tool_name: 'Bash', status: 'ok', duration_ms: 30, body: gridBody },
      }),
      makeRecord('agent.say', {
        id: 'a_stop',
        seq: 3,
        payload: {
          text: `已修复时间轴底部遮挡。\n\n\`\`\`frago-app\n${gridBody}\n\`\`\``,
          model: 'gemini-4-argon-medium',
        },
      }),
    ];

    const talk = talkView(turnRecords);
    const { container } = render(<RecordCard record={talk[1]} sessionId={SID} />);
    expect(screen.getAllByTestId('image-grid-card')).toHaveLength(1);
    expect(container.textContent).not.toContain('frago_ui_component');
  });

  it('frago app ask 命令报错且当轮无有效卡片时，挂载到收尾消息显示运行结果代码块与一行报错小字', () => {
    const failedAskOutput = [
      'Error: single-choice 组件必须提供 --option（格式为 "KEY|LABEL|EFFECT"，至少 1 项）。',
      '[Fix] frago app ask single-choice --question "是否继续？" --option "A|继续|立即执行"',
    ].join('\n');

    const turnRecords: WorkbenchRecord[] = [
      makeRecord('user.say', { id: 'u1', seq: 1, payload: { text: '开始部署' } }),
      makeRecord('tool.call', {
        id: 'tc_ask',
        seq: 2,
        payload: {
          call_id: 'call_ask_1',
          tool_name: 'Bash',
          tool_family: 'shell',
          args: { command: 'frago app ask single-choice --question "是否继续？"' },
        },
      }),
      makeRecord('tool.result', {
        id: 'tr_ask',
        seq: 3,
        payload: {
          call_id: 'call_ask_1',
          tool_name: 'Bash',
          status: 'error',
          duration_ms: 35,
          body: failedAskOutput,
        },
      }),
      makeRecord('agent.say', {
        id: 'a_stop',
        seq: 4,
        payload: {
          text: '请在下方卡片中确认是否继续。',
          model: 'claude-opus-5',
        },
      }),
    ];

    const talk = talkView(turnRecords);
    expect(talk.map((r) => r.id)).toEqual(['u1', 'a_stop']);

    const { container } = render(<RecordCard record={talk[1]} sessionId={SID} />);
    expect(screen.queryByTestId('decision-card')).toBeNull();
    expect(container.querySelector('pre')?.textContent).toContain(
      'Error: single-choice 组件必须提供 --option'
    );
    const brokenLine = screen.getByTestId('decision-broken');
    expect(brokenLine.textContent).toBe(
      '照原文显示——这个 answer-needed-by-human 区块读不了，没有画成卡片：' +
        'single-choice 组件必须提供 --option（格式为 "KEY|LABEL|EFFECT"，至少 1 项）。'
    );
  });

  it('frago app ask 先失败但同轮随后重调成功时，只渲染成功决策卡而不残留报错代码块', () => {
    const failedAskOutput = [
      'Error: single-choice 组件必须提供 --option（格式为 "KEY|LABEL|EFFECT"，至少 1 项）。',
      '[Fix] frago app ask single-choice --question "是否继续？" --option "A|继续|立即执行"',
    ].join('\n');
    const validAskOutput = JSON.stringify({
      frago_ui_component: 'decision-card',
      component_type: 'single-choice',
      data: {
        type: 'single-choice',
        question: '是否继续？',
        options: [
          { key: 'A', label: '继续', effect: '立即执行', recommended: true, reversible: true },
          { key: 'B', label: '取消', effect: '停止执行', recommended: false, reversible: true },
        ],
      },
    });

    const turnRecords: WorkbenchRecord[] = [
      makeRecord('user.say', { id: 'u1', seq: 1, payload: { text: '开始部署' } }),
      makeRecord('tool.result', {
        id: 'tr_fail',
        seq: 2,
        payload: { tool_name: 'Bash', status: 'error', duration_ms: 20, body: failedAskOutput },
      }),
      makeRecord('tool.result', {
        id: 'tr_ok',
        seq: 3,
        payload: { tool_name: 'Bash', status: 'ok', duration_ms: 25, body: validAskOutput },
      }),
      makeRecord('agent.say', {
        id: 'a_stop',
        seq: 4,
        payload: { text: '请在下方卡片中确认是否继续。', model: 'claude-opus-5' },
      }),
    ];

    const talk = talkView(turnRecords);
    const { container } = render(<RecordCard record={talk[1]} sessionId={SID} />);
    expect(screen.getByTestId('decision-card')).toBeTruthy();
    expect(screen.queryByTestId('decision-broken')).toBeNull();
    expect(container.querySelector('pre')).toBeNull();
  });
});

describe('挂载了 <frago-async-callback> 异步回传块的那句话', () => {
  const WORKER_CB =
    '<frago-async-callback kind="worker" mode="new" job_id="disp-beaa67f7b8ea" worker_session_id="core_20261106_115104_b00cf771" status="completed">\n' +
    '【下属 Worker 异步回传】来自 Worker 会话 `core_20261106_115104_b00cf771`（模式：新建执行，内核：`coreagent`）\n' +
    '- 派发单号：`disp-beaa67f7b8ea`\n' +
    '- 任务摘要：# Worker 任务书：阶段四验证\n1. 执行全量回归；\n2. 输出验证结论。\n' +
    '- 执行状态：`completed` (exit_code=0)\n\n' +
    '### Worker 交付结果\n' +
    '已完成验证，**48 项测试全部通过**。\n\n' +
    '---\n' +
    '请作为管理者（Employee）结合领域知识与执行准则审核上述 Worker 产出：\n' +
    '1. 若结论已向人类汇报且内容一致，仅需一句话确认收口，严禁全文复述；否则请精炼提炼要点并向人类给出最终结果与决策建议；\n' +
    '2. 若发现遗漏或需补充验证，可继续向该 Worker（`frago agent --resume core_20261106_115104_b00cf771`）追派任务书。\n' +
    '</frago-async-callback>';

  const EMPLOYEE_FAILED_CB =
    '<frago-async-callback kind="employee" mode="invoke" job_id="disp-998877665544" employee_id="frago-developer" session_id="bbe035d1-73e2-4450-bb69-12fd74bd5587" status="failed">\n' +
    '【同侪员工异步回传】来自 `frago-developer`（会话 `bbe035d1-73e2-4450-bb69-12fd74bd5587`，模式：任务移交）\n' +
    '- 派发单号：`disp-998877665544`\n' +
    '- 原始诉求：修复异步回传卡片渲染\n' +
    '- 执行状态：`failed` (exit_code=2)\n\n' +
    '### 同侪员工返回结论\n' +
    '执行中断：依赖未安装。\n\n' +
    '---\n' +
    '请基于上述同侪员工回传结论，结合你掌握的领域背景与事务围栏进行复核：\n' +
    '若结论已向人类汇报且内容一致，仅需一句话确认收口，严禁全文复述；否则请精炼提炼要点并向人类给出最终结果与决策建议。\n' +
    '</frago-async-callback>';

  it('纯 Worker 异步回传不再顶着「你说」气泡出现，而是渲染为独立回传卡片并剥离标签与尾部样板话术', () => {
    const { container } = render(
      <RecordCard
        record={makeRecord('user.say', { payload: { text: WORKER_CB } })}
        sessionId={SID}
      />
    );
    const card = screen.getByTestId('async-callback-card');
    expect(card).toBeTruthy();
    expect(card.className).toContain('bg-bg-card');
    expect(screen.getByText('Worker 异步回传')).toBeTruthy();
    expect(screen.getByTestId('async-callback-session').textContent).toBe(
      'core_20261106_115104_b00cf771'
    );
    expect(screen.getByTestId('async-callback-job').textContent).toBe('disp-beaa67f7b8ea');
    expect(screen.getByTestId('async-callback-status').textContent).toBe('完成');
    // 成功态去噪：不重复渲染绿色 exit 0，且派发单号收纳进无边框状态流转带（.cb-steps）内
    expect(screen.queryByTestId('async-callback-exit')).toBeNull();
    expect(screen.getByTestId('async-callback-steps').textContent).toContain('disp-beaa67f7b8ea');
    expect(screen.getByTestId('async-callback-steps').textContent).toContain('已入账');

    // 默认折叠：头部与状态可见，正文与任务摘要收起
    const toggleBtn = screen.getByTestId('async-callback-toggle');
    expect(toggleBtn.getAttribute('aria-expanded')).toBe('false');
    expect(screen.queryByTestId('async-callback-body')).toBeNull();
    expect(screen.queryByTestId('async-callback-summary')).toBeNull();

    // 点击头部展开后展示摘要与交付正文
    fireEvent.click(toggleBtn);
    expect(toggleBtn.getAttribute('aria-expanded')).toBe('true');
    expect(screen.getByTestId('async-callback-body').className).toContain('cb-prose');

    // 多行任务摘要默认收起为单行标题，点击后展开完整任务书
    expect(screen.getByTestId('async-callback-summary').textContent).toContain(
      'Worker 任务书：阶段四验证'
    );
    expect(screen.queryByTestId('async-callback-summary-full')).toBeNull();
    fireEvent.click(screen.getByTestId('async-callback-summary-toggle'));
    expect(screen.getByTestId('async-callback-summary-full').textContent).toContain(
      '1. 执行全量回归；'
    );

    // 交付结果走 Rich Markdown 渲染，且不残留 XML 标签、不显示「你说」、不显示尾部管理者样板提示词
    expect(screen.getByTestId('async-callback-body').textContent).toContain(
      '已完成验证，48 项测试全部通过。'
    );
    // 正文容器与同文件等宽输出块一致：限高 230px 并在块内滚动，超长回传不会撑满视口
    const bodyClassName = screen.getByTestId('async-callback-body').className;
    expect(bodyClassName).toContain('max-h-[230px]');
    expect(bodyClassName).toContain('overflow-auto');
    expect(container.textContent).not.toContain('你说');
    expect(container.textContent).not.toContain('frago-async-callback');
    expect(container.textContent).not.toContain('请作为管理者（Employee）');

    // 再次点击头部可正常收起
    fireEvent.click(toggleBtn);
    expect(toggleBtn.getAttribute('aria-expanded')).toBe('false');
    expect(screen.queryByTestId('async-callback-body')).toBeNull();
  });

  it('同侪员工失败回传卡片默认折叠且头部显示 @employeeId、报错红底色与退出码，点击可展开/收起', () => {
    render(
      <RecordCard
        record={makeRecord('user.say', { payload: { text: EMPLOYEE_FAILED_CB } })}
        sessionId={SID}
      />
    );
    const card = screen.getByTestId('async-callback-card');
    expect(card.className).toContain('bg-accent-error-10');
    expect(screen.getByText('同侪员工回传')).toBeTruthy();
    expect(screen.getByTestId('async-callback-employee').textContent).toBe('@frago-developer');
    expect(screen.getByTestId('async-callback-status').textContent).toBe('失败 · 退出码 2');

    const toggleBtn = screen.getByTestId('async-callback-toggle');
    expect(toggleBtn.getAttribute('aria-expanded')).toBe('false');
    expect(screen.queryByTestId('async-callback-body')).toBeNull();

    fireEvent.click(toggleBtn);
    expect(toggleBtn.getAttribute('aria-expanded')).toBe('true');
    expect(screen.getByTestId('async-callback-body').textContent).toContain(
      '执行中断：依赖未安装。'
    );

    fireEvent.click(toggleBtn);
    expect(toggleBtn.getAttribute('aria-expanded')).toBe('false');
    expect(screen.queryByTestId('async-callback-body')).toBeNull();
  });

  it('回传块后紧跟人类文字时，上方渲染异步回传卡片、下方渲染「你说」气泡', () => {
    const { container } = render(
      <RecordCard
        record={makeRecord('user.say', {
          payload: {
            text: `${WORKER_CB}\n查一下本地workbuddy proxy是不是被误关了`,
          },
        })}
        sessionId={SID}
      />
    );
    expect(screen.getByTestId('async-callback-card')).toBeTruthy();
    expect(screen.getByText('你说')).toBeTruthy();
    expect(screen.getByText('查一下本地workbuddy proxy是不是被误关了')).toBeTruthy();
    expect(container.textContent).not.toContain('frago-async-callback');
  });

  it('同源连续两条纯异步回传通过 withQueueOutcomes 归并并显示 ×2 去重角标、四态送达与来源会话跳转', () => {
    const cb1 = makeRecord('user.say', {
      id: 'cb1',
      seq: 1,
      payload: { text: WORKER_CB },
    });
    const cb2 = makeRecord('user.say', {
      id: 'cb2',
      seq: 2,
      payload: {
        text: WORKER_CB.replace('disp-beaa67f7b8ea', 'disp-beaa67f7b8eb'),
      },
    });
    const afterSay = makeRecord('agent.say', {
      id: 'a_after',
      seq: 3,
      payload: { text: '已核对最新回传。' },
    });

    const processed = withQueueOutcomes([cb1, cb2, afterSay]);
    expect(processed).toHaveLength(2);
    expect(processed[0].payload.async_callback_dedupe).toBe(2);
    expect(processed[0].payload.async_callback_stage).toBe('consumed');

    const onSelectSession = vi.fn();
    render(
      <RecordStreamActionsContext.Provider value={{ onSelectSession }}>
        <RecordCard record={processed[0]} sessionId={SID} />
      </RecordStreamActionsContext.Provider>
    );

    expect(screen.getByTestId('async-callback-dedupe').textContent).toContain('×2');
    expect(screen.getByTestId('async-callback-steps').getAttribute('data-stage')).toBe('consumed');
    fireEvent.click(screen.getByTestId('async-callback-jump'));
    expect(onSelectSession).toHaveBeenCalledWith('core_20261106_115104_b00cf771');
  });

  it('批信封 <frago-async-callbacks count="1" delivery="idle-batch"> 渲染为折叠回传卡片且零裸标签外泄', () => {
    const batchOne =
      '<frago-async-callbacks count="1" delivery="idle-batch" priority="background-after-human">\n\n' +
      '【后台异步派发回执汇总】以下 1 项后台异步任务已完成且当前会话处于空闲安全窗口，请结合领域上下文复核关键结论并按需向人类汇报。\n\n' +
      `${WORKER_CB}\n\n` +
      '</frago-async-callbacks>';

    const { container } = render(
      <RecordCard
        record={makeRecord('user.say', { payload: { text: batchOne } })}
        sessionId={SID}
      />
    );

    expect(screen.getAllByTestId('async-callback-card')).toHaveLength(1);
    expect(screen.getByTestId('async-callback-job').textContent).toBe('disp-beaa67f7b8ea');
    expect(screen.queryByTestId('async-callback-body')).toBeNull();
    fireEvent.click(screen.getByTestId('async-callback-toggle'));
    expect(screen.getByTestId('async-callback-body').textContent).toContain(
      '已完成验证，48 项测试全部通过。'
    );
    expect(container.textContent).not.toContain('你说');
    expect(container.textContent).not.toContain('<frago-async-callbacks');
    expect(container.textContent).not.toContain('</frago-async-callback>');
    expect(container.textContent).not.toContain('</frago-async-callbacks>');
    expect(container.textContent).not.toContain('【后台异步派发回执汇总】');
  });

  it('批信封 <frago-async-callbacks count="2" delivery="turn-submit-hitchhike"> 含紧凑降级与省略提示，渲染两张卡片且无裸标签', () => {
    const batchTwo =
      '<frago-async-callbacks count="3" delivery="turn-submit-hitchhike" priority="background-after-human">\n\n' +
      '【优先主线声明】主人的本轮当前请求是唯一最高优先级主线；请先直接、完整回应主人本轮请求。\n' +
      '以下是在此之前由后台完成的异步派发回执，仅作附带参考信息。\n\n' +
      `${WORKER_CB}\n\n` +
      `${EMPLOYEE_FAILED_CB}\n\n` +
      '（因上下文预算上限，其余 1 条回执已省略详情；请查阅 `~/.frago/sessions/async_dispatches/`。）\n\n' +
      '</frago-async-callbacks>';

    const { container } = render(
      <RecordCard
        record={makeRecord('user.say', { payload: { text: batchTwo } })}
        sessionId={SID}
      />
    );

    const cards = screen.getAllByTestId('async-callback-card');
    expect(cards).toHaveLength(2);
    expect(screen.queryByTestId('async-callback-batch-notice')).toBeNull();
    for (const btn of screen.getAllByTestId('async-callback-toggle')) {
      fireEvent.click(btn);
    }
    expect(screen.getByTestId('async-callback-batch-notice').textContent).toContain(
      '其余 1 条回执已省略详情'
    );
    expect(container.textContent).not.toContain('<frago-async-callbacks');
    expect(container.textContent).not.toContain('</frago-async-callback>');
    expect(container.textContent).not.toContain('</frago-async-callbacks>');
    expect(container.textContent).not.toContain('【优先主线声明】');
  });

  it('批信封与人类正文混合时拆出回调卡片并正常保留人类「你说」气泡，零裸标签', () => {
    const mixedBatch =
      '<frago-async-callbacks count="1" delivery="turn-submit-hitchhike" priority="background-after-human">\n\n' +
      '【优先主线声明】主人的本轮当前请求是唯一最高优先级主线。\n\n' +
      `${WORKER_CB}\n\n` +
      '</frago-async-callbacks>\n\n' +
      '请继续核对 8093 实机状态';

    const { container } = render(
      <RecordCard
        record={makeRecord('user.say', { payload: { text: mixedBatch } })}
        sessionId={SID}
      />
    );

    expect(screen.getAllByTestId('async-callback-card')).toHaveLength(1);
    expect(screen.getByText('你说')).toBeTruthy();
    expect(screen.getByText('请继续核对 8093 实机状态')).toBeTruthy();
    expect(container.textContent).not.toContain('<frago-async-callbacks');
    expect(container.textContent).not.toContain('</frago-async-callback>');
    expect(container.textContent).not.toContain('</frago-async-callbacks>');
  });

  it('未闭合/畸形批信封优雅降级渲染不崩溃且不外泄闭合标签', () => {
    const malformed =
      '<frago-async-callbacks count="2" delivery="idle-batch">\n\n' +
      '<frago-async-callback kind="worker" mode="new" job_id="disp-broken-1" worker_session_id="core_broken" status="completed">\n' +
      '### Worker 交付结果\n' +
      '半截回传内容\n' +
      '</frago-async-callback>\n' +
      '</frago-async-callback>\n' +
      '人类后续追问';

    const { container } = render(
      <RecordCard
        record={makeRecord('user.say', { payload: { text: malformed } })}
        sessionId={SID}
      />
    );

    expect(screen.getAllByTestId('async-callback-card')).toHaveLength(1);
    expect(screen.queryByTestId('async-callback-body')).toBeNull();
    fireEvent.click(screen.getByTestId('async-callback-toggle'));
    expect(screen.getByTestId('async-callback-body').textContent).toContain('半截回传内容');
    expect(screen.getByText('人类后续追问')).toBeTruthy();
    expect(container.textContent).not.toContain('<frago-async-callbacks');
    expect(container.textContent).not.toContain('</frago-async-callback>');
    expect(container.textContent).not.toContain('</frago-async-callbacks>');
  });

  it('context.inject 携带 turn-submit-hitchhike 批信封时展开渲染为回调卡片且无裸标签', () => {
    const hitchhikeCtx =
      '<frago-async-callbacks count="1" delivery="turn-submit-hitchhike" priority="background-after-human">\n\n' +
      '【优先主线声明】主人的本轮当前请求是唯一最高优先级主线。\n\n' +
      `${WORKER_CB}\n\n` +
      '</frago-async-callbacks>';

    const { container } = render(
      <RecordCard
        record={makeRecord('context.inject', {
          payload: {
            channel: 'UserPromptSubmit',
            label: 'Hook',
            body: hitchhikeCtx,
          },
        })}
        sessionId={SID}
      />
    );

    fireEvent.click(container.querySelector('button.sys-capsule-hd')!);
    expect(screen.getAllByTestId('async-callback-card')).toHaveLength(1);
    expect(container.textContent).not.toContain('<frago-async-callbacks');
    expect(container.textContent).not.toContain('</frago-async-callback>');
    expect(container.textContent).not.toContain('</frago-async-callbacks>');
  });
});

describe('P0-2 DeliveryTriad 完工验收三要素', () => {
  it('同轮含 Edit 与通过的 vitest 验证命令时自动提取并渲染 delivery-triad，点文件 pill 触发 onOpenFileDiff', () => {
    const turnRecords: WorkbenchRecord[] = [
      makeRecord('user.say', { id: 'u_dt', seq: 1, payload: { text: '修一下 RecordCard 并跑单测' } }),
      makeRecord('tool.call', {
        id: 'tc_edit',
        seq: 2,
        payload: {
          call_id: 'c_edit',
          tool_name: 'Edit',
          args: {
            file_path: '/repo/src/RecordCard.tsx',
            old_string: 'const a = 1;',
            new_string: 'const a = 2;\nconst b = 3;',
          },
        },
      }),
      makeRecord('tool.result', {
        id: 'tr_edit',
        seq: 3,
        payload: { call_id: 'c_edit', tool_name: 'Edit', status: 'ok', body: 'updated' },
      }),
      makeRecord('tool.call', {
        id: 'tc_test',
        seq: 4,
        payload: {
          call_id: 'c_test',
          tool_name: 'Bash',
          args: { command: 'npx vitest run src/RecordCard.test.tsx' },
        },
      }),
      makeRecord('tool.result', {
        id: 'tr_test',
        seq: 5,
        payload: { call_id: 'c_test', tool_name: 'Bash', status: 'ok', body: '12 passed' },
      }),
      makeRecord('agent.say', {
        id: 'a_dt',
        seq: 6,
        payload: { text: '已完成修改并验证通过。', model: 'claude-opus-5' },
      }),
    ];

    const talk = talkView(turnRecords);
    const onOpenFileDiff = vi.fn();
    render(
      <RecordStreamActionsContext.Provider value={{ onOpenFileDiff }}>
        <RecordCard record={talk[1]} sessionId={SID} />
      </RecordStreamActionsContext.Provider>
    );

    const triad = screen.getByTestId('delivery-triad');
    expect(triad).toBeTruthy();
    expect(triad.querySelector('.dt-concl')).toBeNull();
    expect(triad.querySelector('.dt-hd')).toBeNull();
    const fileBtn = screen.getByTestId('delivery-triad-file');
    expect(fileBtn.textContent).toContain('RecordCard.tsx');
    expect(fileBtn.textContent).toContain('+2');
    expect(fileBtn.textContent).toContain('-1');
    fireEvent.click(fileBtn);
    expect(onOpenFileDiff).toHaveBeenCalledWith('/repo/src/RecordCard.tsx');
    expect(screen.getByTestId('delivery-triad-verify').textContent).toContain('npx vitest run');
  });

  it('回复头行不渲染横向分割线，且 Agent 回复上方保留充足留白', () => {
    const { container } = render(
      <RecordCard
        record={makeRecord('agent.say', { payload: { text: '去掉多余分割线并留出边界留白。' } })}
        sessionId={SID}
      />
    );
    const header = container.querySelector('.wb-record-head');
    expect(header).toBeTruthy();
    expect(header?.querySelector('.h-px.bg-border-color')).toBeNull();
    const article = container.querySelector('article[data-kind="agent.say"]');
    expect(article?.className).toContain('pt-3.5');
  });
});

describe('Top-2 Stop 守卫纠偏渲染与原型对齐', () => {
  it('Stop 守卫拦截文本选择退回时，context.inject(hook=Stop, prevented_continuation=true) 自动摊开提示补卡', () => {
    render(
      <RecordCard
        record={makeRecord('context.inject', {
          payload: {
            source: 'hook',
            hook_event: 'Stop',
            prevented_continuation: true,
            blocks: ['[Stop] 禁止裸写纯文本 [单选] 选项列表，请改用 frago app ask 生成交互卡。'],
          },
        })}
        sessionId={SID}
      />
    );
    const inject = screen.getByTestId('hook-inject');
    expect(inject).toBeTruthy();
    expect(inject.textContent).toContain('拦住了收尾');
    expect(inject.textContent).toContain('frago app ask');
  });

  it('agent.say 携带 payload.rectify 时，按主原型 #sessions/card-rectify-single-choice 渲染克制纠偏条与折叠原文抽屉', () => {
    const toolBody = JSON.stringify({
      frago_ui_component: 'decision-card',
      component_type: 'single-choice',
      data: {
        type: 'single-choice',
        question: '这个 skill 装在哪里？',
        options: [
          {
            key: 'A',
            label: '只装在报销目录里',
            effect: '只在整理报销时生效',
            recommended: true,
            reversible: true,
          },
          {
            key: 'B',
            label: '装到全局 ~/.claude/skills/',
            effect: '在任何目录都会触发',
            recommended: false,
            reversible: true,
          },
        ],
      },
    });
    const rawSnippet = '[单选] 这个 skill 装在哪里？\n- 只装在报销目录里（推荐）\n- 装到全局';
    render(
      <RecordCard
        record={makeRecord('agent.say', {
          payload: {
            text: '已完成脚本调试，先确认第一项：',
            ui_component: toolBody,
            rectify: {
              raw_text: rawSnippet,
            },
          },
        })}
        sessionId={SID}
      />
    );

    expect(screen.getByTestId('rectify-strip')).toBeTruthy();
    expect(screen.getByTestId('rectify-badge').textContent).toContain('已自动纠偏');
    expect(screen.getByTestId('decision-card')).toBeTruthy();
    expect(screen.queryByTestId('rectify-raw-drawer')).toBeNull();

    fireEvent.click(screen.getByTestId('rectify-toggle-raw'));
    const drawer = screen.getByTestId('rectify-raw-drawer');
    expect(drawer.textContent).toContain('[单选] 这个 skill 装在哪里？');
  });
});

describe('路线 A 第二阶段：「同岗分身回传」独立原生卡片', () => {
  it('解析 kind="clone" 回传报文并渲染独立原生卡片（头像、模式徽标、depth=1、分派子任务、cwd、预览报告与打开分身会话）', () => {
    const onSelectSession = vi.fn();
    const onPreviewFile = vi.fn();
    const cloneCallbackText = [
      '<frago-async-callback kind="clone" mode="clone" job_id="disp-5a574cf2" employee_id="lenovo" session_id="7ade2b88-b85b-5184-b981-e6c0f0a3f6f6" clone_depth="1" clone_label="APEXP-5128 · 回归报错排查" cwd="/Users/frago/Repos/prod-rec-agent-service-wt-5128" report_file="/Users/frago/.frago/data/lenovo/20261209-apexp-5128/report.md" status="completed">',
      '【同岗分身异步回传】来自 `lenovo` 的 1 层同岗分身（会话 `7ade2b88-b85b-5184-b981-e6c0f0a3f6f6`，模式：分身并发 (clone)）',
      '- 派发单号：`disp-5a574cf2`',
      '- 分身标签：APEXP-5128 · 回归报错排查',
      '- 分派子任务：排查 MasterAgent develop 回归测试报错并落盘诊断报告',
      '- 执行状态：`completed` (exit_code=0)',
      '- 交付报告：`/Users/frago/.frago/data/lenovo/20261209-apexp-5128/report.md`（总计 680 字）',
      '',
      '### 同岗分身交付结果',
      '已复现并定位 develop 分支 2 处回归断言失败根因，完整诊断与修复建议已落盘交付报告。',
      '',
      '---',
      '请基于上述同岗分身回传结果汇总验货：',
      '1. 若结论清晰完整，请整合后在当前会话统一向人类汇报收口；',
      '</frago-async-callback>',
    ].join('\n');

    render(
      <RecordStreamActionsContext.Provider value={{ onSelectSession, onPreviewFile }}>
        <RecordCard
          record={makeRecord('user.say', { payload: { text: cloneCallbackText } })}
          sessionId={SID}
        />
      </RecordStreamActionsContext.Provider>
    );

    const card = screen.getByTestId('clone-callback-card');
    expect(card.className).toContain('cb-card');
    expect(card.className).toContain('is-clone');
    expect(card.getAttribute('data-callback-kind')).toBe('clone');
    expect(screen.getByTestId('cb-clone-av-lenovo')).toBeTruthy();
    expect(card.textContent).toContain('同岗分身回传');
    expect(screen.getByTestId('clone-callback-label').textContent).toContain('APEXP-5128 · 回归报错排查');
    expect(screen.getByTestId('clone-callback-mode').textContent).toBe('分身并发');
    expect(screen.getByTestId('clone-callback-depth').textContent).toBe('depth=1');
    expect(screen.getByTestId('async-callback-exit').textContent).toBe('exit 0');

    // 同岗分身回传卡片默认折叠，头部元信息与底栏按钮直接可用
    const toggleBtn = screen.getByTestId('async-callback-toggle');
    expect(toggleBtn.getAttribute('aria-expanded')).toBe('false');
    expect(screen.queryByTestId('async-callback-summary')).toBeNull();
    expect(screen.queryByTestId('async-callback-body')).toBeNull();

    // 折叠态底栏双按钮仍可直接交互
    fireEvent.click(screen.getByTestId('clone-cb-report-btn'));
    expect(onPreviewFile).toHaveBeenCalledWith(
      '/Users/frago/.frago/data/lenovo/20261209-apexp-5128/report.md'
    );
    fireEvent.click(screen.getByTestId('clone-cb-open-btn'));
    expect(onSelectSession).toHaveBeenCalledWith('7ade2b88-b85b-5184-b981-e6c0f0a3f6f6');

    // 点击头部展开后展示分派子任务、cwd 与剥离样板后的交付正文
    fireEvent.click(toggleBtn);
    expect(toggleBtn.getAttribute('aria-expanded')).toBe('true');
    expect(screen.getByTestId('async-callback-summary').textContent).toContain('分派子任务');
    expect(screen.getByTestId('clone-callback-cwd').textContent).toContain('prod-rec-agent-service-wt-5128');
    // 尾部样板提示词被剥离，只留交付正文
    expect(screen.getByTestId('async-callback-body').textContent).toContain('已复现并定位 develop 分支');
    expect(screen.getByTestId('async-callback-body').textContent).not.toContain('请基于上述同岗分身回传结果汇总验货');

    // 再次点击可收起
    fireEvent.click(toggleBtn);
    expect(toggleBtn.getAttribute('aria-expanded')).toBe('false');
    expect(screen.queryByTestId('async-callback-body')).toBeNull();
  });

  it('mode="clone_resume" 时模式徽标显示「分身续跑」', () => {
    const resumeText = [
      '<frago-async-callback kind="clone" mode="clone_resume" job_id="disp-resume-01" employee_id="lenovo" session_id="7ade2b88-b85b-5184-b981-e6c0f0a3f6f6" clone_depth="1" status="completed">',
      '【同岗分身异步回传】来自 `lenovo` 的 1 层同岗分身（会话 `7ade2b88-b85b-5184-b981-e6c0f0a3f6f6`，模式：分身续跑 (clone_resume)）',
      '- 派发单号：`disp-resume-01`',
      '- 分派子任务：补充回归日志核验',
      '- 执行状态：`completed` (exit_code=0)',
      '',
      '### 同岗分身交付结果',
      '已补齐回归日志与边界断言。',
      '</frago-async-callback>',
    ].join('\n');

    render(
      <RecordCard
        record={makeRecord('user.say', { payload: { text: resumeText } })}
        sessionId={SID}
      />
    );
    expect(screen.getByTestId('clone-callback-mode').textContent).toBe('分身续跑');
  });
});

describe('AgentSay 非 stop 过程消息视觉弱化（progressState）', () => {
  it('progress 态渲染为「过程」轻头部、紧凑顶距与 wb-say-progress 正文类', () => {
    const { container } = render(
      <RecordCard
        record={makeRecord('agent.say', {
          payload: { text: '**正在检查** `RecordCard.tsx` 实现。' },
        })}
        sessionId={SID}
        progressState="progress"
      />
    );
    const article = container.querySelector('article[data-kind="agent.say"]');
    expect(article?.getAttribute('data-say-role')).toBe('progress');
    expect(article?.className).toContain('pt-1.5');
    expect(container.querySelector('.wb-record-head')?.textContent).toContain('过程');
    const md = container.querySelector('.markdown-content');
    expect(md?.className).toContain('wb-say-progress');
    expect(md?.className).not.toContain('text-text-primary');
  });

  it('progress-live 态豁免降级：显示「进行中」与 wb-say-progress-live', () => {
    const { container } = render(
      <RecordCard
        record={makeRecord('agent.say', {
          payload: { text: '正在执行前端构建与测试...' },
        })}
        sessionId={SID}
        streaming
        progressState="progress-live"
      />
    );
    const article = container.querySelector('article[data-kind="agent.say"]');
    expect(article?.getAttribute('data-say-role')).toBe('progress-live');
    expect(article?.className).toContain('pt-2');
    expect(container.querySelector('.wb-record-head')?.textContent).toContain('进行中');
    const md = container.querySelector('.markdown-content');
    expect(md?.className).toContain('wb-say-progress-live');
  });

  it('final 态保持「回复」头部、舒展顶距与主正文墨色', () => {
    const { container } = render(
      <RecordCard
        record={makeRecord('agent.say', {
          payload: { text: '全部测试通过，已交付。' },
        })}
        sessionId={SID}
        progressState="final"
      />
    );
    const article = container.querySelector('article[data-kind="agent.say"]');
    expect(article?.getAttribute('data-say-role')).toBe('final');
    expect(article?.className).toContain('pt-3.5');
    expect(container.querySelector('.wb-record-head')?.textContent).toContain('回复');
    const md = container.querySelector('.markdown-content');
    expect(md?.className).toContain('text-text-primary');
    expect(md?.className).not.toContain('wb-say-progress');
  });

  it('子轨迹 agent.say 不受过程弱化影响', () => {
    const { container } = render(
      <RecordCard
        record={makeRecord('agent.say', {
          agent_path: ['sub-agent-1'],
          payload: { text: '子轨迹输出' },
        })}
        sessionId={SID}
        progressState="progress"
      />
    );
    const article = container.querySelector('article[data-kind="agent.say"]');
    expect(article?.getAttribute('data-say-role')).toBeNull();
    expect(container.querySelector('.wb-record-head')?.textContent).toContain('回复');
    const md = container.querySelector('.markdown-content');
    expect(md?.className).not.toContain('wb-say-progress');
  });
});
