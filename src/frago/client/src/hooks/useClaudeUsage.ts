/**
 * useClaudeUsage — 本机 Claude Code 订阅额度。
 *
 * **界面不轮询。** 探测本身要跑一次 claude、花三秒钟，那是服务端每十分钟做一次的事；
 * 这边打开时读一次缓存，之后等服务端在数变了时推过来。
 *
 * **代码层禁用态静默跳过**：当后端 `disabled_harnesses` 包含 `claude`（或调用方显式传入
 * `disabled: true`）时，直接跳过网络请求并忽略 WS 推送，返回 `null`，确保侧边栏与 OS 2.0
 * 零残留、零小红点、零无效请求。
 */

import { useCallback, useEffect, useState } from 'react';
import { getClaudeUsage } from '@/api';
import { MessageType } from '@/api/websocket';
import { useWebSocket } from './useWebSocket';
import {
  getCachedDisabledHarnesses,
  subscribeAgentClientsCache,
} from './useAgentClients';
import { isHarnessDisabled } from '@/ontology/readonlyProjection';
import type { ClaudeUsage } from '@/types/api';

const USAGE_TYPES = [MessageType.DATA_CLAUDE_USAGE];

export interface UseClaudeUsageOptions {
  /** 显式禁用标记（例如后端 `disabled_harnesses` 包含 `claude` 时传 true）。 */
  disabled?: boolean;
}

export function useClaudeUsage(options?: UseClaudeUsageOptions): ClaudeUsage | null {
  const [cacheDisabled, setCacheDisabled] = useState<boolean>(() =>
    isHarnessDisabled('claude', getCachedDisabledHarnesses()),
  );
  const [usage, setUsage] = useState<ClaudeUsage | null>(null);

  useEffect(() => {
    const sync = () => {
      setCacheDisabled(isHarnessDisabled('claude', getCachedDisabledHarnesses()));
    };
    sync();
    return subscribeAgentClientsCache(sync);
  }, []);

  const isDisabled = Boolean(options?.disabled || cacheDisabled);

  useEffect(() => {
    if (isDisabled) {
      setUsage(null);
      return;
    }
    let alive = true;
    getClaudeUsage()
      .then((data) => {
        if (!alive) return;
        if (!data || data.disabled || !data.available) {
          setUsage(null);
        } else {
          setUsage(data);
        }
      })
      .catch(() => {
        // 拿不到就当这台机器答不出：栏底少三根条子，不弹错。
        if (alive) setUsage(null);
      });
    return () => {
      alive = false;
    };
  }, [isDisabled]);

  const onMessage = useCallback(
    (message: { data?: Record<string, unknown> }) => {
      if (isDisabled) return;
      const data = message.data?.data as ClaudeUsage | undefined;
      if (!data) return;
      if (data.disabled || !data.available) {
        setUsage(null);
      } else {
        setUsage(data);
      }
    },
    [isDisabled],
  );

  useWebSocket({ messageTypes: USAGE_TYPES, onMessage, enabled: !isDisabled });

  return isDisabled ? null : usage;
}
