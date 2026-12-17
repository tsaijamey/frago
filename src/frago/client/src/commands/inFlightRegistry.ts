/**
 * InFlightRegistry — L2 指令与传输网关层的在途请求存活锁注册表（脱离 React 组件生命周期）。
 *
 * 职责：
 * - 持有每个在途客户端意图（clientIntentId）的存活锁与 AbortController；
 * - 为慢后端（5–30s 正常投递延迟）提供确定性的“请求仍在正常挂起”证明，彻底消除 5s 误报回滚红条；
 * - 切会话或组件卸载绝不销毁存活锁；仅在请求收到响应、网络异常断开或用户主动中止会话时释放。
 */

import type { OptimisticIntentKind } from '@/ontology/runtime';

export interface InFlightEntry {
  clientIntentId: string;
  sessionId: string;
  kind: OptimisticIntentKind;
  startedAt: number;
  controller: AbortController;
}

class InFlightRegistry {
  private readonly entries = new Map<string, InFlightEntry>();

  register(params: {
    clientIntentId: string;
    sessionId: string;
    kind: OptimisticIntentKind;
    startedAt?: number;
    controller?: AbortController;
  }): InFlightEntry {
    const entry: InFlightEntry = {
      clientIntentId: params.clientIntentId,
      sessionId: params.sessionId,
      kind: params.kind,
      startedAt: params.startedAt ?? Date.now(),
      controller: params.controller ?? new AbortController(),
    };
    this.entries.set(entry.clientIntentId, entry);
    return entry;
  }

  release(clientIntentId: string): boolean {
    return this.entries.delete(clientIntentId);
  }

  has(clientIntentId: string): boolean {
    return this.entries.has(clientIntentId);
  }

  get(clientIntentId: string): InFlightEntry | undefined {
    return this.entries.get(clientIntentId);
  }

  getAliveIntentIds(): Set<string> {
    return new Set(this.entries.keys());
  }

  hasAliveForSession(sessionId: string, kind?: OptimisticIntentKind): boolean {
    for (const entry of this.entries.values()) {
      if (entry.sessionId !== sessionId) continue;
      if (kind && entry.kind !== kind) continue;
      return true;
    }
    return false;
  }

  /** 用户主动中止某会话时，中止其所有直发与拍板在途请求并释放存活锁。 */
  abortSession(sessionId: string): string[] {
    const abortedIds: string[] = [];
    for (const [id, entry] of this.entries.entries()) {
      if (entry.sessionId !== sessionId) continue;
      if (entry.kind !== 'outbound' && entry.kind !== 'decision_answer') continue;
      try {
        entry.controller.abort();
      } catch {
        /* ignore abort errors */
      }
      this.entries.delete(id);
      abortedIds.push(id);
    }
    return abortedIds;
  }

  clear(): void {
    this.entries.clear();
  }
}

export const inFlightRegistry = new InFlightRegistry();

export function resetInFlightRegistry(): void {
  inFlightRegistry.clear();
}
