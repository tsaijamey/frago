/**
 * useAgentClients 缓存、localStorage 轻量快照、启动预热与并发请求合并单元测试。
 */

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, renderHook, waitFor } from '@testing-library/react';
import {
  resetAgentClientsCache,
  useAgentClients,
  warmupAgentClients,
  type AgentsResponse,
} from '@/hooks/useAgentClients';

const SAMPLE_PAYLOAD: AgentsResponse = {
  agents: [
    {
      agent_type: 'claude',
      display_name: 'Claude Code',
      installed: true,
      path: '/usr/local/bin/claude',
      family: 'claude-code',
      selectable: true,
      reason: null,
      id_origin: 'caller',
    },
    {
      agent_type: 'agy',
      display_name: 'Antigravity',
      installed: true,
      path: '/Users/frago/.local/bin/agy',
      family: 'agy',
      selectable: true,
      reason: null,
      id_origin: 'claimed',
    },
  ],
  default: 'claude',
  main_default: {
    role: 'main',
    agent_kernel: 'claude',
    follows_main: false,
    resolution_source: 'main_default',
    availability: 'ready',
    blocked: false,
    block_reason: null,
  },
  worker_default: null,
  availability: { claude: 'ready', agy: 'ready' },
};

describe('useAgentClients 快照缓存、请求合并与预热', () => {
  beforeEach(() => {
    localStorage.clear();
    resetAgentClientsCache();
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
    resetAgentClientsCache();
    localStorage.clear();
  });

  it('并发挂载多个 Hook 与 warmupAgentClients 自动合并为单条在途 HTTP 请求', async () => {
    let resolveFetch!: (res: Response) => void;
    const fetchMock = vi.fn(
      () =>
        new Promise<Response>((resolve) => {
          resolveFetch = resolve;
        })
    );
    vi.stubGlobal('fetch', fetchMock);

    const h1 = renderHook(() => useAgentClients(true));
    const h2 = renderHook(() => useAgentClients(true));
    const warmPromise = warmupAgentClients();

    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(h1.result.current.ready).toBe(false);
    expect(h2.result.current.ready).toBe(false);
    expect(h1.result.current.loading).toBe(true);
    expect(h2.result.current.loading).toBe(true);

    await act(async () => {
      resolveFetch(new Response(JSON.stringify(SAMPLE_PAYLOAD), { status: 200 }));
      await warmPromise;
    });

    await waitFor(() => {
      expect(h1.result.current.ready).toBe(true);
      expect(h2.result.current.ready).toBe(true);
      expect(h1.result.current.loading).toBe(false);
      expect(h2.result.current.loading).toBe(false);
    });
    expect(h1.result.current.agents).toHaveLength(2);
    expect(h2.result.current.agents).toHaveLength(2);
    // 已写入 localStorage 轻量快照供刷新后首帧水合
    expect(localStorage.getItem('frago-workbench-agent-clients-v1')).toContain('"agy"');
  });

  it('刷新页面后首帧直接从 localStorage 快照 0ms 水合（loading=false，不闪现探测中）', async () => {
    localStorage.setItem(
      'frago-workbench-agent-clients-v1',
      JSON.stringify({ savedAt: Date.now(), payload: SAMPLE_PAYLOAD })
    );

    let resolveBg!: (res: Response) => void;
    const fetchMock = vi.fn(
      () =>
        new Promise<Response>((resolve) => {
          resolveBg = resolve;
        })
    );
    vi.stubGlobal('fetch', fetchMock);

    const { result } = renderHook(() => useAgentClients(true));
    // 首帧即已有完整清单且非 loading，无需干等后端探测返回
    expect(result.current.ready).toBe(true);
    expect(result.current.loading).toBe(false);
    expect(result.current.agents.map((a) => a.agent_type)).toEqual(['claude', 'agy']);

    await act(async () => {
      resolveBg(new Response(JSON.stringify(SAMPLE_PAYLOAD), { status: 200 }));
      await Promise.resolve();
    });
  });

  it('resetAgentClientsCache 清空内存与 localStorage，warmupAgentClients({ refresh: true }) 透传 ?refresh=1', async () => {
    const urls: string[] = [];
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      urls.push(String(input));
      return new Response(JSON.stringify(SAMPLE_PAYLOAD), { status: 200 });
    });
    vi.stubGlobal('fetch', fetchMock);

    await warmupAgentClients();
    expect(localStorage.getItem('frago-workbench-agent-clients-v1')).toBeTruthy();

    resetAgentClientsCache();
    expect(localStorage.getItem('frago-workbench-agent-clients-v1')).toBeNull();

    await warmupAgentClients({ refresh: true });
    expect(urls).toEqual(['/api/workbench/agents', '/api/workbench/agents?refresh=1']);
  });
});
