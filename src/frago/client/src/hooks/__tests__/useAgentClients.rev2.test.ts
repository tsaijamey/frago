/**
 * 默认内核这一档在前端的判定：默认只来自服务端，临时切换绝不写进浏览器记忆。
 *
 * 盯的是三件人真会撞上的事：
 *
 * 1. **浏览器里存着上次挑的那一家时，默认仍取设置页里的那一家。** 从前
 *    `localStorage['frago-workbench-last-agent']` 的优先级高于后端配置，人只要临时切
 *    一次，之后每一场新会话都忘了切回主力。
 * 2. **配好的默认那家后来没了时，照样选中它。** 界面据此显示成「当前就是这个、但它现在
 *    用不了」，而不是悄悄换一家顶上——静默换一家正是这件事要消灭的东西。
 * 3. **未专配的岗位（含全部历史员工）跟随默认主 Agent**，不拿自己历史记的
 *    `agent_kernel` 顶掉它。
 */

import { describe, expect, it, beforeEach } from 'vitest';

import {
  employeeFollowsMain,
  pickDefaultAgent,
  resolveEmployeeKernel,
  type AgentClient,
  type RoleKernelDefault,
} from '../useAgentClients';

function agent(agentType: string, selectable = true): AgentClient {
  return {
    agent_type: agentType,
    display_name: agentType,
    installed: true,
    path: `/usr/local/bin/${agentType}`,
    family: agentType,
    selectable,
    reason: selectable ? null : 'agent.notInstalled',
    id_origin: 'caller',
  };
}

function roleDefault(agentKernel: string, blocked = false): RoleKernelDefault {
  return {
    role: 'main',
    agent_kernel: agentKernel,
    follows_main: false,
    resolution_source: 'main_default',
    availability: blocked ? 'not_installed' : 'ready',
    blocked,
    block_reason: blocked ? 'agent.defaultNotInstalled' : null,
  };
}

const AGENTS = [agent('claude'), agent('codex'), agent('opencode', false)];

beforeEach(() => {
  localStorage.clear();
});

describe('pickDefaultAgent', () => {
  it('取设置页里的默认主 Agent', () => {
    expect(pickDefaultAgent(AGENTS, 'claude', roleDefault('codex'))).toBe('codex');
  });

  it('浏览器里存着上次挑的那一家时，不采信它', () => {
    localStorage.setItem('frago-workbench-last-agent', 'claude');

    expect(pickDefaultAgent(AGENTS, 'claude', roleDefault('codex'))).toBe('codex');
  });

  it('默认那家现在挑不了时不选中它 —— 界面亮警示条，让人自己挑', () => {
    const stale = roleDefault('opencode', true);

    // opencode 在这一份清单里 selectable=false。这里不替人挑一家顶上，
    // 界面那边会亮出「你配的那家没了」并给两个出口。
    expect(pickDefaultAgent(AGENTS, 'claude', stale)).toBe('claude');
  });

  it('没有设置页那份实况时退回服务端建议的兜底值', () => {
    expect(pickDefaultAgent(AGENTS, 'claude', null)).toBe('claude');
  });

  it('兜底值也挑不了时退回清单里第一个能挑的', () => {
    expect(pickDefaultAgent(AGENTS, 'opencode', null)).toBe('claude');
  });

  it('一家都挑不了时给 null，不摆一个点了必错的值', () => {
    expect(pickDefaultAgent([agent('codex', false)], 'codex', roleDefault('codex', true))).toBe(
      null
    );
  });

  it('清单里没有配好的那一家时，退回服务端建议的兜底值', () => {
    // 清单只认得注册表里那几家；配好的值不在其中（比如内核刚被换掉）时不硬塞。
    expect(pickDefaultAgent([agent('claude')], 'claude', roleDefault('agy'))).toBe('claude');
  });
});

describe('resolveEmployeeKernel', () => {
  it('未专配的岗位（含缺字段的历史员工）跟随默认主 Agent', () => {
    expect(
      resolveEmployeeKernel(
        { agent_kernel: 'codex', kernel_mode: 'follow_main' },
        roleDefault('claude'),
        'claude'
      )
    ).toBe('claude');

    // 历史员工文件没有 kernel_mode 这个字段。
    expect(
      resolveEmployeeKernel({ agent_kernel: 'codex' }, roleDefault('claude'), 'claude')
    ).toBe('claude');
  });

  it('岗位专配固定的用自己那一家', () => {
    expect(
      resolveEmployeeKernel(
        { agent_kernel: 'codex', kernel_mode: 'pinned' },
        roleDefault('claude'),
        'claude'
      )
    ).toBe('codex');
  });

  it('没选员工时给的是默认主 Agent', () => {
    expect(resolveEmployeeKernel(null, roleDefault('codex'), 'claude')).toBe('codex');
  });
});

describe('employeeFollowsMain', () => {
  it('缺字段 / 跟随档为真，专配档为假', () => {
    expect(employeeFollowsMain({ agent_kernel: 'codex' })).toBe(true);
    expect(employeeFollowsMain({ agent_kernel: 'codex', kernel_mode: 'follow_main' })).toBe(true);
    expect(employeeFollowsMain({ agent_kernel: 'codex', kernel_mode: 'pinned' })).toBe(false);
    expect(employeeFollowsMain(null)).toBe(true);
  });
});
