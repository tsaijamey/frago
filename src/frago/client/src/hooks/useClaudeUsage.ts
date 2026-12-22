/**
 * useClaudeUsage — 本机 Claude Code 订阅额度。
 *
 * **界面不轮询。** 探测本身要跑一次 claude、花三秒钟，那是服务端每十分钟做一次的事；
 * 这边打开时读一次缓存，之后等服务端在数变了时推过来。
 *
 * **首帧就绪与代码层禁用双门控**：
 * - 在全新无 localStorage 缓存的浏览器冷启动首帧，等待 `useAgentClients` 完成首次就绪
 *   （命中缓存或首次 `/api/workbench/agents` 返回）后再决定是否拉取，避免冷启动竞态抢跑请求；
 * - 当 `disabled: true`、后端 `disabled_harnesses` 包含 `claude` 或客户端清单尚未就绪时，
 *   既不发起 `/api/system/claude-usage` HTTP 请求，也不订阅对应 WS 事件。
 */

import { useCallback, useEffect, useState } from 'react';
import { getClaudeUsage } from '@/api';
import { MessageType } from '@/api/websocket';
import { useWebSocket } from './useWebSocket';
import {
  getCachedDisabledHarnesses,
  isAgentClientsReady,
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
  const [clientsGate, setClientsGate] = useState<{ ready: boolean; disabled: boolean }>(() => ({
    ready: isAgentClientsReady(),
    disabled: isHarnessDisabled('claude', getCachedDisabledHarnesses()),
  }));
  const [usage, setUsage] = useState<ClaudeUsage | null>(null);

  useEffect(() => {
    const sync = () => {
      const ready = isAgentClientsReady();
      const disabled = isHarnessDisabled('claude', getCachedDisabledHarnesses());
      setClientsGate((prev) =>
        prev.ready === ready && prev.disabled === disabled ? prev : { ready, disabled },
      );
    };
    sync();
    return subscribeAgentClientsCache(sync);
  }, []);

  const isDisabled = Boolean(options?.disabled || clientsGate.disabled);
  const canLoad = !isDisabled && clientsGate.ready;

  useEffect(() => {
    if (!canLoad) {
      if (isDisabled) {
        setUsage(null);
      }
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
  }, [canLoad, isDisabled]);

  const onMessage = useCallback(
    (message: { data?: Record<string, unknown> }) => {
      if (!canLoad) return;
      const data = message.data?.data as ClaudeUsage | undefined;
      if (!data) return;
      if (data.disabled || !data.available) {
        setUsage(null);
      } else {
        setUsage(data);
      }
    },
    [canLoad],
  );

  useWebSocket({ messageTypes: USAGE_TYPES, onMessage, enabled: canLoad });

  return isDisabled ? null : usage;
}
