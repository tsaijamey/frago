import { describe, expect, it, vi } from 'vitest';
import { act, renderHook } from '@testing-library/react';
import { humanReplyText, repliesAfter, useDecisionCards } from '../useDecisionCards';
import type { RecordKind, WorkbenchRecord } from '../useWorkbenchRecords';

let n = 0;
function rec(kind: RecordKind, payload: Record<string, unknown> = {}, agent_path: string[] = []): WorkbenchRecord {
  n += 1;
  return {
    id: `r${n}`,
    session_id: 's',
    group_id: null,
    seq: n,
    ts: 1_000 * n,
    kind,
    agent_path,
    payload,
    raw_available: false,
  };
}

describe('谁算人的答复', () => {
  it('人直接说的、插话算；斜杠命令、子 agent、队友转来的不算', () => {
    expect(humanReplyText(rec('user.say', { text: '好' }))).toBe('好');
    expect(humanReplyText(rec('context.inject', { channel: 'queued_command', body: '插一句' }))).toBe('插一句');
    expect(humanReplyText(rec('user.say', { text: 'x', command: '/rename' }))).toBeNull();
    expect(humanReplyText(rec('user.say', { text: 'x' }, ['sub']))).toBeNull();
    expect(humanReplyText(rec('user.say', { text: '【frago team】帮我看一下' }))).toBeNull();
  });

  it('每条 agent 回复之后人的第一句话就是它的答复', () => {
    const a1 = rec('agent.say', { text: '卡 1' });
    const a2 = rec('agent.say', { text: '卡 2' });
    const u1 = rec('user.say', { text: '【answer】A · x —— y' });
    const a3 = rec('agent.say', { text: '卡 3' });
    const tool = rec('tool.call', {});
    const map = repliesAfter([a1, a2, u1, a3, tool]);
    expect(map.get(a1.id)).toBe(u1);
    expect(map.get(a2.id)).toBe(u1);
    expect(map.has(a3.id)).toBe(false);
  });
});

describe('useDecisionCards', () => {
  it('点了先本地锁住；发送失败按信封编号撤掉，卡片重新可点', () => {
    const card = rec('agent.say', { text: '卡' });
    const onSendStart = vi.fn(() => 'out-1');
    const onSendFailed = vi.fn();
    const { result } = renderHook(() =>
      useDecisionCards({ sessionId: 's', records: [card], blockedReason: null, onSendStart, onSendFailed })
    );
    expect(result.current.host.answerOf(card.id)).toBeNull();

    act(() => result.current.host.answer(card.id, '【answer】A · x —— y'));
    expect(result.current.answer?.text).toBe('【answer】A · x —— y');
    expect(result.current.host.answerOf(card.id)?.kind).toBe('pending');

    act(() => {
      result.current.onSendStart('【answer】A · x —— y', 0);
    });
    expect(onSendStart).toHaveBeenCalledTimes(1);
    act(() => result.current.onSendFailed('out-1'));
    expect(onSendFailed).toHaveBeenCalledWith('out-1');
    expect(result.current.host.answerOf(card.id)).toBeNull();
  });

  it('记录里见到答复：卡片发的是 card，自己打字的是 own-words', () => {
    const c1 = rec('agent.say', { text: '卡' });
    const u1 = rec('user.say', { text: '【answer】A · x —— y' });
    const c2 = rec('agent.say', { text: '卡' });
    const u2 = rec('user.say', { text: '先别动' });
    const { result } = renderHook(() =>
      useDecisionCards({ sessionId: 's', records: [c1, u1, c2, u2], blockedReason: null, onSendStart: () => undefined })
    );
    expect(result.current.host.answerOf(c1.id)).toEqual({ kind: 'card', text: '【answer】A · x —— y', at: u1.ts });
    expect(result.current.host.answerOf(c2.id)?.kind).toBe('own-words');
  });

  it('这场发不出去时 canAnswer 为假，原因照搬', () => {
    const { result } = renderHook(() =>
      useDecisionCards({ sessionId: null, records: [], blockedReason: 'k', onSendStart: () => undefined })
    );
    expect(result.current.host.canAnswer).toBe(false);
    expect(result.current.host.blockedReason).toBe('k');
  });

  it('切换 sessionId 当帧立即隐去上一场的 answer，不在新会话首帧残留', () => {
    const card = { ...rec('agent.say', { text: '卡' }), session_id: 'session-a' };
    const { result, rerender } = renderHook(
      ({ sid }) =>
        useDecisionCards({
          sessionId: sid,
          records: [card],
          blockedReason: null,
          onSendStart: () => 'out-1',
        }),
      { initialProps: { sid: 'session-a' } }
    );
    act(() => result.current.host.answer(card.id, '【answer】A · 立即重启'));
    expect(result.current.answer?.text).toBe('【answer】A · 立即重启');

    rerender({ sid: 'session-b' });
    expect(result.current.answer).toBeNull();
  });

  it('浮窗提交的【answer】在队列排队中时，立即锁定尾部未决交互卡为 pending，撤销队列后恢复可点', () => {
    const oldCard = rec('agent.say', { text: '历史旧卡' });
    const oldReply = rec('user.say', { text: '【answer】B · 旧选项' });
    const askResult = rec('tool.result', {
      status: 'ok',
      body: '{"frago_ui_component":"decision-card","question":"选哪条？"}',
    });
    const tailSay = rec('agent.say', { text: '请拍板确认。' });
    const records = [oldCard, oldReply, askResult, tailSay];

    const { result, rerender } = renderHook(
      ({ queuedItems }) =>
        useDecisionCards({
          sessionId: 's',
          records,
          blockedReason: null,
          queuedItems,
          onSendStart: () => undefined,
        }),
      {
        initialProps: {
          queuedItems: [
            { text: '【answer】A · 先打样 —— 只做 1 镜', created_at: 99_000 },
          ] as Array<{ text?: string; created_at?: number }>,
        },
      }
    );

    // 历史旧卡保持原 card 状态不受影响
    expect(result.current.host.answerOf(oldCard.id)).toEqual({
      kind: 'card',
      text: '【answer】B · 旧选项',
      at: oldReply.ts,
    });
    // 尾部未决卡片（含 tool.result 与随后的说明正文）均同步进入 pending 锁态
    expect(result.current.host.answerOf(askResult.id)).toEqual({
      kind: 'pending',
      text: '【answer】A · 先打样 —— 只做 1 镜',
      at: 99_000,
    });
    expect(result.current.host.answerOf(tailSay.id)).toEqual({
      kind: 'pending',
      text: '【answer】A · 先打样 —— 只做 1 镜',
      at: 99_000,
    });

    // 若用户撤销了队列中的【answer】，卡片立即解锁恢复可点
    rerender({ queuedItems: [] });
    expect(result.current.host.answerOf(askResult.id)).toBeNull();
  });

  it('跨会话硬校验：异源卡片调用 host.answer 时当场拒发，同源卡片正常携带归属编号直发', async () => {
    const fetchMock = vi.fn(
      async (_url: RequestInfo | URL, _init?: RequestInit) =>
        new Response(JSON.stringify({ status: 'activating' }), { status: 200 })
    );
    vi.stubGlobal('fetch', fetchMock);
    const onSendStart = vi.fn();

    const cleanerSid = '845e782b-77e9-4f0c-a7c6-c29fb0872b01';
    const filmmakerSid = '63bc056f-1732-41bb-8fb8-0866f6cc1103';
    const localCard: WorkbenchRecord = {
      ...rec('agent.say', { text: '本地卡片' }),
      id: 'ag264',
      session_id: cleanerSid,
    };

    const { result } = renderHook(() =>
      useDecisionCards({
        sessionId: cleanerSid,
        records: [localCard],
        blockedReason: null,
        directSubmit: true,
        onSendStart,
      })
    );

    // 1. 异源卡片（63bc056f）误触发到 845e782b -> 立即拦截，零 fetch、零 onSendStart
    act(() => {
      result.current.host.answer('ag990', '【answer】A · 验收通过，合入并重拼全片', filmmakerSid);
    });
    expect(onSendStart).not.toHaveBeenCalled();
    expect(fetchMock).not.toHaveBeenCalled();

    // 2. 同源卡片（845e782b）正常直发并附带 card_record_id 与 card_session_id
    await act(async () => {
      result.current.host.answer(localCard.id, '【answer】A · 清理浏览器与构建缓存', cleanerSid);
      await Promise.resolve();
    });
    expect(onSendStart).toHaveBeenCalledTimes(1);
    expect(fetchMock).toHaveBeenCalledTimes(1);
    const body = JSON.parse(String(fetchMock.mock.calls[0][1]?.body ?? '{}'));
    expect(body).toMatchObject({
      text: '【answer】A · 清理浏览器与构建缓存',
      card_record_id: 'ag264',
      card_session_id: cleanerSid,
    });
    expect(typeof body.client_intent_id).toBe('string');

    vi.unstubAllGlobals();
  });
});
