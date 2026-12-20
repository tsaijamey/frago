/**
 * RecordStream 视图层跨会话归属隔离回归测试。
 *
 * 复现场景：子会话 `1dfc716f` 渲染时若上游意外混入父会话 `e6930012` 的记录，
 * RecordStream 入口必须按 `sessionId` 严格过滤，确保父会话内容不进入 DOM。
 */
import { render, screen } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import RecordStream from '../RecordStream';
import type { WorkbenchRecord } from '@/hooks/useWorkbenchRecords';

const PARENT_SID = 'e6930012-a8b6-4679-a236-0488ede1914f';
const CHILD_SID = '1dfc716f-1a74-42cc-a77c-ea030ca8e533';

function makeSay(sessionId: string, id: string, seq: number, text: string): WorkbenchRecord {
  return {
    id,
    session_id: sessionId,
    group_id: null,
    seq,
    ts: 1_797_483_529_000 + seq * 1000,
    kind: 'agent.say',
    agent_path: [],
    payload: { text, model: 'gemini-4-neon-high', provider: null },
    raw_available: true,
  };
}

describe('RecordStream 跨会话归属隔离', () => {
  it('按 sessionId 过滤异源父会话记录，页面只渲染当前会话内容', () => {
    const childRecord = makeSay(CHILD_SID, 'ag31:say', 61, '这是子会话自身的评审结论');
    const leakedParentRecord = makeSay(
      PARENT_SID,
      'ag1282:say',
      2496,
      '这是父会话的串台内容，绝对不该出现在子会话页面'
    );

    const { rerender } = render(
      <RecordStream
        sessionId={CHILD_SID}
        records={[childRecord, leakedParentRecord]}
        loading={false}
        loadingOlder={false}
        hasOlder={false}
        error={null}
        onLoadOlder={() => {}}
      />
    );

    expect(screen.getByText('这是子会话自身的评审结论')).toBeTruthy();
    expect(screen.queryByText('这是父会话的串台内容，绝对不该出现在子会话页面')).toBeNull();

    // 切到父会话时，同一批记录里只渲染父会话记录，不串入子会话记录
    rerender(
      <RecordStream
        sessionId={PARENT_SID}
        records={[childRecord, leakedParentRecord]}
        loading={false}
        loadingOlder={false}
        hasOlder={false}
        error={null}
        onLoadOlder={() => {}}
      />
    );

    expect(screen.getByText('这是父会话的串台内容，绝对不该出现在子会话页面')).toBeTruthy();
    expect(screen.queryByText('这是子会话自身的评审结论')).toBeNull();
  });
});
