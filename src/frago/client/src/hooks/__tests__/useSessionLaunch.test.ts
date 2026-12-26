/**
 * 新会话从「点了创建」到「界面上真的有它」这段路。
 *
 * 三家分两条：claude 的编号点完创建当场就有，codex / opencode 要等它自己报。两条最后
 * 汇到同一处——会话进了清单，这块启动状态就该让位。
 *
 * 认编号那条路会去问服务端，这里用替身顶掉；轮询的第一拍在 700ms，所以这几条用真时钟等。
 */

import { act, renderHook, waitFor } from '@testing-library/react';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import {
  LAUNCH_CEILING_MS,
  LAUNCH_LIVENESS_CEILING_MS,
  useSessionLaunch,
} from '../useSessionLaunch';
import { getWebSocketClient, MessageType } from '@/api/websocket';
import type { PendingLaunch } from '../useAgentClients';
import type { WorkbenchSession } from '../useWorkbenchSessions';
import i18n from '@/i18n';

const SID = '00a02979-7eb4-5c70-94ae-867c8281e3f6';
const HANDLE = 'launch-1';

beforeAll(async () => {
  await i18n.changeLanguage('zh');
});

beforeEach(() => {
  // 「正在启动」那一档现在会问手把。默认答一个没出错、编号已有的假手把，让没在测这条
  // 路的用例不因一次真实 fetch 被带进失败档。
  stubPending(() => pending({ session_id: SID }));
});

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

function pending(over: Partial<PendingLaunch> = {}): PendingLaunch {
  return {
    handle: HANDLE,
    agent: 'codex',
    display_name: 'codex',
    cwd: '/Users/frago/Repos/frago',
    session_id: null,
    error: null,
    finished: false,
    ...over,
  };
}

function session(sid: string): WorkbenchSession {
  return {
    session_id: sid,
    family: 'claude-code',
    title: '新会话',
    directory: '/Users/frago/Repos/frago',
    status: 'running',
  } as WorkbenchSession;
}

/** 顶替「问这次新建报编号没有」那条接口。 */
function stubPending(answer: () => PendingLaunch) {
  vi.stubGlobal(
    'fetch',
    vi.fn(async () => ({ ok: true, json: async () => answer() }) as Response)
  );
}

describe('新会话正在启动', () => {
  it('claude 的编号当场就有，直接进「正在启动」并把中栏切过去', () => {
    const onReady = vi.fn();
    const { result } = renderHook(() =>
      useSessionLaunch({ sessions: [], reload: () => {}, onReady })
    );

    act(() => {
      result.current.begin(pending({ session_id: SID, display_name: 'Claude Code' }), '把日志翻出来');
    });

    expect(result.current.launch?.phase).toBe('warming');
    expect(result.current.launch?.sessionId).toBe(SID);
    // 那句话要留着：等待期间界面上只有它是人自己的东西。
    expect(result.current.launch?.text).toBe('把日志翻出来');
    expect(onReady).toHaveBeenCalledWith(SID);
  });

  it('编号要等的那两家先停在「正在认领编号」，报出来才转档', async () => {
    let reported = false;
    stubPending(() => pending({ session_id: reported ? SID : null }));
    const onReady = vi.fn();
    const { result } = renderHook(() =>
      useSessionLaunch({ sessions: [], reload: () => {}, onReady })
    );

    act(() => {
      result.current.begin(pending(), '起一场新的');
    });
    expect(result.current.launch?.phase).toBe('claiming');
    expect(onReady).not.toHaveBeenCalled();

    reported = true;
    await waitFor(() => expect(result.current.launch?.phase).toBe('warming'), { timeout: 4000 });
    expect(result.current.launch?.sessionId).toBe(SID);
    expect(onReady).toHaveBeenCalledWith(SID);
  });

  it('会话进了清单，这块就让位——它替的正是那一行', async () => {
    const onReady = vi.fn();
    const { result, rerender } = renderHook(
      ({ sessions }) => useSessionLaunch({ sessions, reload: () => {}, onReady }),
      { initialProps: { sessions: [] as WorkbenchSession[] } }
    );

    act(() => {
      result.current.begin(pending({ session_id: SID }), '起一场新的');
    });
    expect(result.current.launch).not.toBeNull();

    rerender({ sessions: [session(SID)] });
    await waitFor(() => expect(result.current.launch).toBeNull());
  });

  it('中栏正开着这一场时，进了清单照样让位——不许等 agent 开口', async () => {
    /**
     * 这一条钉的是一次真事故。判据一度被改成"中栏正开着这一场时，等 agent 动了才让
     * 位"，理由是想让人看清那两步。代价是这块卡会挂死：新起的那一场在清单里还不算
     * "在跑"，记录流因此既不轮询也没人推，agent 说没说话这一侧根本问不到，卡就一直
     * 站在中栏挡着不走。退场判据只能挂在这一侧看得见的事实上。
     */
    const { result, rerender } = renderHook(
      ({ sessions }) =>
        useSessionLaunch({
          sessions,
          reload: () => {},
          onReady: () => {},
          recordsSessionId: null,
          // 记录一条都还没有，也不该拦着它让位。
          recordCount: 0,
        }),
      { initialProps: { sessions: [] as WorkbenchSession[] } }
    );

    act(() => {
      result.current.begin(pending({ session_id: SID }), '起一场新的');
    });
    expect(result.current.launch).not.toBeNull();

    rerender({ sessions: [session(SID)] });
    await waitFor(() => expect(result.current.launch).toBeNull());
  });

  it('清单还没扫到它，但它已经写下第一笔了，同样让位', async () => {
    const { result, rerender } = renderHook(
      ({ n }) =>
        useSessionLaunch({
          sessions: [],
          reload: () => {},
          onReady: () => {},
          recordsSessionId: n > 0 ? SID : null,
          recordCount: n,
        }),
      { initialProps: { n: 0 } }
    );

    act(() => {
      result.current.begin(pending({ session_id: SID }), '起一场新的');
    });
    expect(result.current.launch).not.toBeNull();

    rerender({ n: 3 });
    await waitFor(() => expect(result.current.launch).toBeNull());
  });

  it('中栏手上还是上一场的记录时，不许当成新这一场写下了第一笔', async () => {
    /**
     * 钉的是一次真事故：人从一场有内容的会话里点新建，中栏切到新编号的那一次渲染里
     * 手上还是上一场的记录，启动卡一挂上就被当成"已经写下第一笔"撤掉，人根本看不见它。
     */
    const OLD = '11111111-2222-4333-8444-555555555555';
    const { result, rerender } = renderHook(
      ({ owner, n }) =>
        useSessionLaunch({
          sessions: [],
          reload: () => {},
          onReady: () => {},
          recordsSessionId: owner,
          recordCount: n,
        }),
      { initialProps: { owner: OLD as string | null, n: 40 } }
    );

    act(() => {
      result.current.begin(pending({ session_id: SID }), '起一场新的');
    });
    rerender({ owner: OLD, n: 40 });
    await new Promise((r) => setTimeout(r, 50));
    expect(result.current.launch).not.toBeNull();

    // 下一拍清空了，卡照样挂着。
    rerender({ owner: null, n: 0 });
    await new Promise((r) => setTimeout(r, 50));
    expect(result.current.launch).not.toBeNull();
  });

  it('没起来就停在那儿说原因，不自己消失——一关了之，人连刚打的字都找不回来', async () => {
    stubPending(() => pending({ error: 'codex 起不来：命令没找到' }));
    const { result } = renderHook(() =>
      useSessionLaunch({ sessions: [], reload: () => {}, onReady: () => {} })
    );

    act(() => {
      result.current.begin(pending(), '起一场新的');
    });

    await waitFor(() => expect(result.current.launch?.phase).toBe('failed'), { timeout: 4000 });
    expect(result.current.launch?.error).toContain('命令没找到');
    expect(result.current.launch?.text).toBe('起一场新的');

    act(() => result.current.dismiss());
    expect(result.current.launch).toBeNull();
  });

  it('claude 的编号当场就有，后台起失败会照抄服务端的原话转成失败', async () => {
    stubPending(() => pending({ session_id: SID, error: 'Claude Code 没起来：tmux 会话起不来' }));
    const { result } = renderHook(() =>
      useSessionLaunch({ sessions: [], reload: () => {}, onReady: () => {} })
    );

    act(() => {
      result.current.begin(pending({ session_id: SID, display_name: 'Claude Code' }), '把日志翻出来');
    });
    expect(result.current.launch?.phase).toBe('warming');

    await waitFor(() => expect(result.current.launch?.phase).toBe('failed'), { timeout: 4000 });
    // 原因照抄服务端的说法，不是页面自己编的一句。
    expect(result.current.launch?.error).toContain('Claude Code 没起来');
    // 那句话和原因都留着，等人自己收——一关了之，人连刚打的字都找不回来。
    expect(result.current.launch?.text).toBe('把日志翻出来');

    act(() => result.current.dismiss());
    expect(result.current.launch).toBeNull();
  });

  it('claude 路径下会话先进了清单，就让位——后台问到的失败不抢这一下', async () => {
    // 手把里其实已经写了起失败，但清单先扫到这一场了：该让位就让位。
    stubPending(() => pending({ session_id: SID, error: 'Claude Code 没起来' }));
    const { result, rerender } = renderHook(
      ({ sessions }) =>
        useSessionLaunch({ sessions, reload: () => {}, onReady: () => {} }),
      { initialProps: { sessions: [] as WorkbenchSession[] } }
    );

    act(() => {
      result.current.begin(pending({ session_id: SID, display_name: 'Claude Code' }), '起一场新的');
    });
    expect(result.current.launch?.phase).toBe('warming');

    rerender({ sessions: [session(SID)] });
    await waitFor(() => expect(result.current.launch).toBeNull(), { timeout: 4000 });
  });

  it('90 秒还没在清单里出现，转成失败而不是悄悄消失', async () => {
    vi.useFakeTimers();
    stubPending(() => pending({ session_id: SID }));
    const { result } = renderHook(() =>
      useSessionLaunch({ sessions: [], reload: () => {}, onReady: () => {} })
    );

    act(() => {
      result.current.begin(pending({ session_id: SID, display_name: 'Claude Code' }), '起一场新的');
    });
    expect(result.current.launch?.phase).toBe('warming');

    act(() => {
      vi.advanceTimersByTime(LAUNCH_CEILING_MS + 1000);
    });
    // 不消失：转成失败，原因是句人话，卡留着等人收。
    expect(result.current.launch?.phase).toBe('failed');
    expect(result.current.launch?.error).toContain('90');

    act(() => result.current.dismiss());
    expect(result.current.launch).toBeNull();
  });

  it('等待认领超时先进入失败后，若后台随后认到编号并出现在清单里，假报错卡自动让位并选中该会话', async () => {
    let claimedSid: string | null = null;
    stubPending(() => pending({ session_id: claimedSid }));
    const onReady = vi.fn();
    const { result, rerender } = renderHook(
      ({ sessions }) => useSessionLaunch({ sessions, reload: () => {}, onReady }),
      { initialProps: { sessions: [] as WorkbenchSession[] } }
    );

    vi.useFakeTimers();
    act(() => {
      result.current.begin(pending({ display_name: 'Antigravity CLI' }), '起一场 agy 会话');
    });
    expect(result.current.launch?.phase).toBe('claiming');

    // 前端 90s 兜底先到点，进入 failed 且此时 sessionId 仍为 null
    act(() => {
      vi.advanceTimersByTime(LAUNCH_CEILING_MS + 1000);
    });
    expect(result.current.launch?.phase).toBe('failed');
    expect(result.current.launch?.sessionId).toBeNull();
    vi.useRealTimers();

    // 几秒后后台认领成功，且左栏会话清单刷出了该会话
    claimedSid = SID;
    rerender({ sessions: [session(SID)] });

    await waitFor(() => expect(result.current.launch).toBeNull(), { timeout: 4000 });
    expect(onReady).toHaveBeenCalledWith(SID);
  });

  it('支持多槽位按 handle 并存互不覆盖，独立消费 session_launch_stage（含冷启动回退与活体保活）并独立 dismiss', () => {
    const handlers = new Map<string, Set<(msg: { type: string; timestamp: string; data?: Record<string, unknown> }) => void>>();
    const ws = getWebSocketClient();
    const onSpy = vi.spyOn(ws, 'on').mockImplementation((type, cb) => {
      const key = String(type);
      if (!handlers.has(key)) handlers.set(key, new Set());
      handlers.get(key)!.add(cb as never);
      return () => {
        handlers.get(key)?.delete(cb as never);
      };
    });
    const emit = (type: string, data: Record<string, unknown>) => {
      handlers.get(type)?.forEach((fn) => fn({ type, timestamp: '2026-12-21T14:55:00Z', data }));
    };

    try {
      const onReady = vi.fn();
      const { result } = renderHook(() =>
        useSessionLaunch({ sessions: [], reload: () => {}, onReady })
      );

      act(() => {
        result.current.begin(
          pending({ handle: 'webui-a', agent: 'agy', display_name: 'Antigravity CLI', stage: 'launching', stage_label: '正在启动会话进程', employee_id: 'frago-developer' }),
          '第一项任务'
        );
        result.current.begin(
          pending({ handle: 'webui-b', agent: 'agy', display_name: 'Antigravity CLI', stage: 'launching', stage_label: '正在启动会话进程', employee_id: 'frago-pm' }),
          '第二项任务'
        );
      });

      expect(result.current.launches).toHaveLength(2);
      expect(result.current.launches.map((l) => l.handle)).toEqual(['webui-b', 'webui-a']);

      // 推进 webui-a：launching -> submitting -> claiming(活体保活) -> 回退 launching -> failed(受控错误码)
      act(() => {
        emit(MessageType.SESSION_LAUNCH_STAGE, {
          handle: 'webui-a',
          agent: 'agy',
          display_name: 'Antigravity CLI',
          cwd: '/Users/frago/Repos/frago',
          session_id: null,
          stage: 'submitting',
          stage_label: '正在发送首条消息',
          stage_started_at: 1000,
          elapsed_ms: 5000,
          stage_elapsed_ms: 200,
          claim_budget_s: 40,
          claim_elapsed_ms: null,
          liveness_guard_active: false,
          error: null,
          error_code: null,
          finished: false,
          employee_id: 'frago-developer',
        });
      });
      const slotA1 = result.current.launches.find((l) => l.handle === 'webui-a')!;
      expect(slotA1.stage).toBe('submitting');
      expect(slotA1.stageLabel).toBe('正在发送首条消息');

      act(() => {
        emit(MessageType.SESSION_LAUNCH_STAGE, {
          handle: 'webui-a',
          stage: 'claiming',
          stage_label: '正在认领会话编号',
          claim_elapsed_ms: 40200,
          liveness_guard_active: true,
        });
      });
      const slotA2 = result.current.launches.find((l) => l.handle === 'webui-a')!;
      expect(slotA2.stage).toBe('claiming');
      expect(slotA2.livenessGuardActive).toBe(true);
      expect(slotA2.claimElapsedMs).toBe(40200);

      // webui-b 不受影响仍停留在 launching
      expect(result.current.launches.find((l) => l.handle === 'webui-b')?.stage).toBe('launching');

      // webui-b 独立失败，webui-a 独立认领成功
      act(() => {
        emit(MessageType.SESSION_LAUNCH_RESOLVED, {
          handle: 'webui-b',
          stage: 'failed',
          error: '终端漂移已拦截',
          error_code: 'submit_view_drifted',
          finished: true,
        });
        emit(MessageType.SESSION_LAUNCH_RESOLVED, {
          handle: 'webui-a',
          stage: 'ready',
          stage_label: '会话已就绪',
          session_id: SID,
          elapsed_ms: 42300,
          finished: false,
        });
      });

      const slotB = result.current.launches.find((l) => l.handle === 'webui-b')!;
      expect(slotB.phase).toBe('failed');
      expect(slotB.errorCode).toBe('submit_view_drifted');
      expect(result.current.launches.find((l) => l.handle === 'webui-a')?.sessionId).toBe(SID);
      expect(onReady).toHaveBeenCalledWith(SID);

      // 按 handle 精准移除失败槽位，保留另一槽位
      act(() => {
        result.current.dismiss('webui-b');
      });
      expect(result.current.launches.map((l) => l.handle)).toEqual(['webui-a']);
    } finally {
      onSpy.mockRestore();
    }
  });

  it('活体保活激活（liveness_guard_active=true）时放宽 90s 前端兜底上限至 180s，且支持跨页就绪保留不自动清除', async () => {
    vi.useFakeTimers();
    stubPending(() =>
      pending({
        handle: 'webui-live',
        stage: 'claiming',
        liveness_guard_active: true,
        claim_elapsed_ms: 41000,
      })
    );

    const { result, rerender } = renderHook(
      ({ sessions, retire }: { sessions: WorkbenchSession[]; retire: boolean }) =>
        useSessionLaunch({
          sessions,
          reload: () => {},
          onReady: () => {},
          shouldRetireWhenPresent: () => retire,
        }),
      { initialProps: { sessions: [] as WorkbenchSession[], retire: false } }
    );

    act(() => {
      result.current.begin(
        pending({
          handle: 'webui-live',
          stage: 'claiming',
          liveness_guard_active: true,
        }),
        '长思考任务'
      );
    });

    // 超过 90s 时因活体闸门激活，绝不提前误报超时
    act(() => {
      vi.advanceTimersByTime(LAUNCH_CEILING_MS + 5_000);
    });
    expect(result.current.launches[0].phase).toBe('claiming');

    // 直到 180s 保活上限才兜底收敛
    act(() => {
      vi.advanceTimersByTime(LAUNCH_LIVENESS_CEILING_MS - LAUNCH_CEILING_MS);
    });
    expect(result.current.launches[0].phase).toBe('failed');

    // 另起一条就绪槽位：在跨页态（shouldRetireWhenPresent=false）下，即便 sessions 刷出也不被清除
    act(() => {
      result.current.dismiss('webui-live');
      result.current.begin(
        pending({ handle: 'webui-ready', session_id: SID, stage: 'ready' }),
        '跨页就绪测试'
      );
    });
    rerender({ sessions: [session(SID)], retire: false });
    expect(result.current.launches).toHaveLength(1);
    expect(result.current.launches[0].stage).toBe('ready');

    // 当用户切回目标页（retire=true）后自动让位
    rerender({ sessions: [session(SID)], retire: true });
    expect(result.current.launches).toHaveLength(0);
  });

  it('viewingSessionId 命中当前新会话但首条真实记录尚未落盘时，不因 inList 先到而提前蒸发首句气泡，待首条记录落盘后无缝退场', async () => {
    const { result, rerender } = renderHook(
      ({
        sessions,
        recordsSessionId,
        recordCount,
      }: {
        sessions: WorkbenchSession[];
        recordsSessionId: string | null;
        recordCount: number;
      }) =>
        useSessionLaunch({
          sessions,
          reload: () => {},
          onReady: () => {},
          viewingSessionId: SID,
          recordsSessionId,
          recordCount,
        }),
      {
        initialProps: {
          sessions: [] as WorkbenchSession[],
          recordsSessionId: null as string | null,
          recordCount: 0,
        },
      }
    );

    act(() => {
      result.current.begin(pending({ session_id: SID, stage: 'ready' }), '首句气泡绝不闪退');
    });
    expect(result.current.launch?.text).toBe('首句气泡绝不闪退');

    // 新会话进入列表但首条真实记录尚未到达（recordCount=0）：首句气泡必须保持存活
    rerender({
      sessions: [session(SID)],
      recordsSessionId: SID,
      recordCount: 0,
    });
    await new Promise((r) => setTimeout(r, 40));
    expect(result.current.launch).not.toBeNull();
    expect(result.current.launch?.text).toBe('首句气泡绝不闪退');

    // 首条真实记录到达（recordCount=1）：原位无缝退场
    rerender({
      sessions: [session(SID)],
      recordsSessionId: SID,
      recordCount: 1,
    });
    await waitFor(() => expect(result.current.launch).toBeNull());
  });

  it('启动空窗期追问队列支持增删调序，且启动失败后原位重试（retry）完整保全原话、附件与已排队追问', async () => {
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.includes('/api/workbench/sessions') && init?.method === 'POST') {
        return {
          ok: true,
          json: async () =>
            pending({
              handle: 'launch-retried-2',
              agent: 'codex',
              display_name: 'codex',
              session_id: 'sid-retried-2',
              stage: 'ready',
            }),
        } as Response;
      }
      return {
        ok: true,
        json: async () => pending({ handle: 'launch-retried-2', session_id: 'sid-retried-2' }),
      } as Response;
    });
    vi.stubGlobal('fetch', fetchMock);

    const onReady = vi.fn();
    const { result } = renderHook(() =>
      useSessionLaunch({ sessions: [], reload: () => {}, onReady })
    );

    act(() => {
      result.current.begin(
        pending({ handle: 'launch-fail-1', stage: 'failed', error: '代理进程意外退出' }),
        '检查仓库的 PR 请求',
        {
          text: '检查仓库的 PR 请求',
          images: [],
          documents: [],
          cwd: '/Users/frago/Repos/frago',
          agent: 'codex',
        }
      );
      result.current.enqueueFollowUp('launch-fail-1', {
        text: '追问一：按风险排序',
        images: [],
        documents: [],
        skills: [],
        employees: [],
      });
      result.current.enqueueFollowUp('launch-fail-1', {
        text: '追问二：附带回归单测结果',
        images: [],
        documents: [],
        skills: [],
        employees: [],
      });
    });

    expect(result.current.launch?.queuedFollowUps?.map((q) => q.text)).toEqual([
      '追问一：按风险排序',
      '追问二：附带回归单测结果',
    ]);

    const secondId = result.current.launch!.queuedFollowUps![1].id;
    act(() => {
      result.current.moveFollowUp('launch-fail-1', secondId, 'up');
    });
    expect(result.current.launch?.queuedFollowUps?.map((q) => q.text)).toEqual([
      '追问二：附带回归单测结果',
      '追问一：按风险排序',
    ]);

    await act(async () => {
      await result.current.retry('launch-fail-1');
    });

    expect(result.current.launch?.handle).toBe('launch-retried-2');
    expect(result.current.launch?.phase).toBe('warming');
    expect(result.current.launch?.sessionId).toBe('sid-retried-2');
    expect(result.current.launch?.queuedFollowUps?.map((q) => q.text)).toEqual([
      '追问二：附带回归单测结果',
      '追问一：按风险排序',
    ]);
    expect(onReady).toHaveBeenCalledWith('sid-retried-2');
  });

  it('启动空窗期尚有未移交的追问草稿时绝不提前退场，待草稿清空后再无缝卸载槽位', async () => {
    const { result, rerender } = renderHook(
      ({
        sessions,
        recordsSessionId,
        recordCount,
      }: {
        sessions: WorkbenchSession[];
        recordsSessionId: string | null;
        recordCount: number;
      }) =>
        useSessionLaunch({
          sessions,
          reload: () => {},
          onReady: () => {},
          viewingSessionId: SID,
          recordsSessionId,
          recordCount,
        }),
      {
        initialProps: {
          sessions: [] as WorkbenchSession[],
          recordsSessionId: null as string | null,
          recordCount: 0,
        },
      }
    );

    act(() => {
      result.current.begin(pending({ session_id: SID, stage: 'ready' }), '首句已发出');
      result.current.enqueueFollowUp(HANDLE, {
        text: '高速落盘时也不能丢的追问',
        images: [],
        documents: [],
        skills: [],
        employees: [],
      });
    });

    // 即使列表与首条真实记录同时到达，只要 queuedFollowUps 尚未移交清空，槽位仍保留
    rerender({
      sessions: [session(SID)],
      recordsSessionId: SID,
      recordCount: 2,
    });
    await new Promise((r) => setTimeout(r, 40));
    expect(result.current.launch).not.toBeNull();
    expect(result.current.launch?.queuedFollowUps).toHaveLength(1);

    // 移交完毕清空追问列表后，槽位立即无缝退场
    act(() => {
      result.current.replaceFollowUps(HANDLE, []);
    });
    await waitFor(() => expect(result.current.launch).toBeNull());
  });
});
