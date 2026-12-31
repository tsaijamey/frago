/**
 * SessionCommands — L2 指令与传输网关层（纯 TypeScript，脱离 React 组件生命周期）。
 *
 * 职责：
 * - 统一托管会话发送、打断发送、决策卡作答、人工队列增删改序、一键只读核对与主动中断；
 * - 发起时自动采集 baselineRecordMaxSeq / baselineAbortEpoch / baselineServerBootId 并登记存活锁（inFlightRegistry）；
 * - 严禁返回或写入面向用户的 UI 文案字符串，仅写入结构化 IntentLifecycleState 与 IntentErrorCode（R3-C5）。
 */

import { inFlightRegistry } from '@/commands/inFlightRegistry';
import {
  getIntentLifecycleState,
  isIntentActive,
  type IntentErrorCode,
  type OptimisticIntentKind,
} from '@/ontology/runtime';
import { getSessionSyncEngine } from '@/services/sessionSyncEngine';
import { useSessionLedgerStore, type LedgerQueuedItem } from '@/stores/sessionLedgerStore';

const API_BASE_URL = import.meta.env.VITE_API_URL || '';
let intentSeq = 0;
/** 用户在乐观排队项尚在途时点击「撤销/编辑」的本地取消集合，避免回包后再留幽灵项。 */
const cancelledOptimisticQueueIds = new Set<string>();

function nextClientIntentId(prefix: string): string {
  intentSeq += 1;
  return `${prefix}-${Date.now()}-${intentSeq}`;
}

export interface HttpErrorMeta {
  errorKind?: string | null;
  blockReason?: string | null;
  reasonCode?: string | null;
}

export function classifyHttpErrorCode(
  status: number,
  kind: OptimisticIntentKind,
  meta?: HttpErrorMeta
): IntentErrorCode {
  if (status === 404) return 'session_not_found';
  if (status === 409) {
    const errorKind = typeof meta?.errorKind === 'string' ? meta.errorKind.trim() : '';
    const blockReason = typeof meta?.blockReason === 'string' ? meta.blockReason.trim() : '';
    const reasonCode = typeof meta?.reasonCode === 'string' ? meta.reasonCode.trim() : '';
    if (errorKind === 'busy' || blockReason === 'running') {
      return 'session_busy';
    }
    if (errorKind === 'view_drifted' || blockReason === 'submit_view_drifted') {
      return 'terminal_view_drifted';
    }
    if (errorKind === 'submit_unconfirmed') {
      return 'submit_unconfirmed';
    }
    // 优先识别本体细粒度启动阻断 reason_code（兼容 error_kind=startup_auth_or_trust_blocked 附带精准 reason_code 的新契约）
    if (
      reasonCode === 'startup_onboarding_required' ||
      errorKind === 'startup_onboarding_required'
    ) {
      return 'startup_onboarding_required';
    }
    if (reasonCode === 'startup_modal_blocked' || errorKind === 'startup_modal_blocked') {
      return 'startup_modal_blocked';
    }
    if (
      reasonCode === 'startup_single_writer_locked' ||
      errorKind === 'startup_single_writer_locked'
    ) {
      return 'startup_single_writer_locked';
    }
    if (
      reasonCode === 'startup_quota_or_billing_blocked' ||
      errorKind === 'startup_quota_or_billing_blocked'
    ) {
      return 'startup_quota_or_billing_blocked';
    }
    if (errorKind === 'session_record_missing' || reasonCode === 'startup_session_missing') {
      return 'session_record_missing';
    }
    if (
      errorKind === 'startup_auth_or_trust_blocked' ||
      reasonCode === 'startup_auth_required' ||
      reasonCode === 'startup_trust_required'
    ) {
      return 'startup_auth_or_trust_blocked';
    }
    if (errorKind === 'startup_process_exited' || reasonCode === 'startup_process_exited') {
      return 'startup_process_exited';
    }
    if (errorKind === 'startup_not_ready' || reasonCode === 'startup_not_ready') {
      return 'startup_not_ready';
    }
    if (errorKind === 'kernel_unavailable' || reasonCode === 'kernel_unavailable') {
      return 'kernel_unavailable';
    }
    return 'session_conflict';
  }
  if (status >= 500) return 'server_unavailable';
  if (kind === 'queue_add') return 'queue_add_failed';
  if (kind === 'queue_delete') return 'queue_delete_failed';
  if (kind === 'queue_reorder') return 'queue_reorder_failed';
  if (kind === 'queue_resume') return 'queue_resume_failed';
  if (kind === 'decision_answer') return 'decision_submit_failed';
  return 'send_rejected';
}

/**
 * 仅提取后端错误响应体的结构化枚举字段（error_kind / block_reason / reason_code），
 * 严守 R3-C5：不读取、不拼接、不向界面透传 errBody.detail。
 */
async function parseHttpErrorMeta(res: Response): Promise<{
  blockReason: string | null;
  errorKind: string | null;
  reasonCode: string | null;
}> {
  let blockReason: string | null = null;
  let errorKind: string | null = null;
  let reasonCode: string | null = null;
  try {
    const errBody = (await res.json()) as {
      block_reason?: unknown;
      error_kind?: unknown;
      reason_code?: unknown;
    };
    if (typeof errBody?.block_reason === 'string' && errBody.block_reason.trim()) {
      blockReason = errBody.block_reason.trim();
    }
    if (typeof errBody?.error_kind === 'string' && errBody.error_kind.trim()) {
      errorKind = errBody.error_kind.trim();
    }
    if (typeof errBody?.reason_code === 'string' && errBody.reason_code.trim()) {
      reasonCode = errBody.reason_code.trim();
    }
  } catch {
    /* non-JSON error body */
  }
  return { blockReason, errorKind, reasonCode };
}

function isAbortError(err: unknown): boolean {
  return Boolean(err && typeof err === 'object' && (err as { name?: unknown }).name === 'AbortError');
}

export interface SendCommandParams {
  sessionId: string;
  text: string;
  images?: string[];
  documents?: { name: string; data: string }[];
  skills?: string[];
  employees?: string[];
  wait?: boolean;
  kind?: 'outbound' | 'decision_answer';
  source?: 'composer' | 'card' | 'modal' | 'recipe_overlay';
  recordId?: string;
  /** 拍板卡原始归属会话编号：与 sessionId 不一致时前端网关直接拒发并透传给后端双端校验。 */
  cardSessionId?: string | null;
  /** 意图入账后同步回调真实 clientIntentId，供页面把 riding / quote / branch 绑定至同一单号（P1-5）。 */
  onIntentCreated?: (clientIntentId: string) => void;
}

export interface SendCommandResult {
  clientIntentId: string;
  outcome: 'settled' | 'accepted_queued' | 'superseded_or_aborted' | 'failed' | 'reconcile_offline';
  errorCode?: IntentErrorCode;
  blockReason?: string | null;
  queueSuspended?: boolean;
  abortEpoch?: number;
}

/**
 * 统一发送指令（直发消息与决策卡作答共享本网关，确保存活锁、基线序号与终态不可逆严格一致）。
 */
export async function sendSessionMessage(params: SendCommandParams): Promise<SendCommandResult> {
  const {
    sessionId,
    text,
    images = [],
    documents = [],
    skills = [],
    employees = [],
    wait,
    kind = 'outbound',
    source = 'composer',
    recordId,
    cardSessionId,
    onIntentCreated,
  } = params;

  const clientIntentId = nextClientIntentId(kind === 'decision_answer' ? 'dec' : 'out');
  const normalizedCardSid = (cardSessionId ?? '').trim() || null;
  if (normalizedCardSid && normalizedCardSid !== sessionId) {
    return {
      clientIntentId,
      outcome: 'failed',
      errorCode: 'session_conflict',
      blockReason: 'card_session_mismatch',
    };
  }

  const store = useSessionLedgerStore.getState();
  const existing = store.sessionsById[sessionId];
  const now = Date.now();

  const baselineRecordMaxSeq =
    existing?.records.items.length
      ? Math.max(
          existing.watermark.recordMaxSeq,
          existing.records.items[existing.records.items.length - 1]?.seq ?? 0
        )
      : existing?.watermark.recordMaxSeq ?? 0;

  store.addOptimisticIntent({
    clientIntentId,
    sessionId,
    kind,
    text: text.trim(),
    lifecycleState: 'queued_local',
    baselineRecordMaxSeq,
    baselineAbortEpoch: existing?.watermark.abortEpoch ?? 0,
    baselineServerBootId: existing?.watermark.serverBootId ?? store.serverBootId,
    source,
    recordId,
    skills: skills.length ? [...skills] : undefined,
    employees: employees.length ? [...employees] : undefined,
    attachments: images.length + documents.length,
    createdAt: now,
    updatedAt: now,
  });

  const lock = inFlightRegistry.register({
    clientIntentId,
    sessionId,
    kind,
    startedAt: now,
  });
  store.transitionOptimisticIntent(sessionId, clientIntentId, 'in_flight', { nowMs: now });
  onIntentCreated?.(clientIntentId);

  try {
    const res = await fetch(
      `${API_BASE_URL}/api/workbench/sessions/${encodeURIComponent(sessionId)}/send`,
      {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        signal: lock.controller.signal,
        body: JSON.stringify({
          text,
          images,
          documents,
          skills,
          ...(employees.length ? { employees } : {}),
          ...(wait === false ? { wait: false } : {}),
          ...(recordId ? { card_record_id: recordId } : {}),
          ...(normalizedCardSid ? { card_session_id: normalizedCardSid } : {}),
          ...(kind === 'decision_answer' && (recordId || normalizedCardSid)
            ? { client_intent_id: clientIntentId }
            : {}),
        }),
      }
    );

    if (!res.ok) {
      const { blockReason, errorKind, reasonCode } = await parseHttpErrorMeta(res);
      const errorCode = classifyHttpErrorCode(res.status, kind, {
        errorKind,
        blockReason,
        reasonCode,
      });
      const latest = useSessionLedgerStore.getState();
      const { accepted } = latest.transitionOptimisticIntent(sessionId, clientIntentId, 'failed', {
        errorCode,
      });
      if (!accepted) {
        // 已被记录流或主动中止置为终态，严格遵守终态不可逆
        const current = latest.sessionsById[sessionId]?.optimistic.find(
          (it) => it.clientIntentId === clientIntentId
        );
        const st = current ? getIntentLifecycleState(current) : 'settled';
        return {
          clientIntentId,
          outcome: st === 'superseded_or_aborted' ? 'superseded_or_aborted' : 'settled',
        };
      }
      return { clientIntentId, outcome: 'failed', errorCode, blockReason };
    }

    const body = (await res.json()) as {
      status?: string;
      block_reason?: string | null;
      queue_suspended?: boolean;
      abort_epoch?: number;
      item_id?: string;
      items?: LedgerQueuedItem[];
      queue_rev?: number;
      effective_blocked_by_card?: boolean;
      head_is_card_answer?: boolean;
      server_boot_id?: string;
    };

    const latest = useSessionLedgerStore.getState();
    if (Array.isArray(body.items)) {
      latest.applyQueueSnapshot(sessionId, {
        items: body.items,
        queueRev: typeof body.queue_rev === 'number' ? body.queue_rev : undefined,
        abortEpoch: typeof body.abort_epoch === 'number' ? body.abort_epoch : undefined,
        queueSuspended: body.queue_suspended,
        blockReason: body.block_reason,
        effectiveBlockedByCard: body.effective_blocked_by_card,
        headIsCardAnswer: body.head_is_card_answer,
        serverBootId: body.server_boot_id ?? null,
        allowUnversioned: typeof body.queue_rev !== 'number',
      });
    }
    if (
      typeof body.abort_epoch === 'number' ||
      typeof body.queue_suspended === 'boolean' ||
      body.block_reason !== undefined
    ) {
      latest.applyRuntimeSnapshot(
        sessionId,
        {
          queueSuspended: body.queue_suspended,
          blockReason: body.block_reason,
          abortEpoch: body.abort_epoch,
        },
        { abortEpoch: body.abort_epoch }
      );
    }

    const engine = getSessionSyncEngine();
    if (body.status === 'queued') {
      latest.transitionOptimisticIntent(sessionId, clientIntentId, 'accepted_queued', {
        acceptedQueueItemId: body.item_id,
      });
      if (kind === 'decision_answer') {
        engine.broadcastEvent({
          type: 'decision_answered',
          sessionId,
          excludeClientIntentId: clientIntentId,
        });
      }
      if (engine.isStarted()) {
        void engine.reconcileSessionIds([sessionId]);
      }
      return {
        clientIntentId,
        outcome: 'accepted_queued',
        blockReason: body.block_reason ?? null,
        queueSuspended: body.queue_suspended,
        abortEpoch: body.abort_epoch,
      };
    }

    latest.transitionOptimisticIntent(sessionId, clientIntentId, 'settled');
    if (kind === 'decision_answer') {
      engine.broadcastEvent({
        type: 'decision_answered',
        sessionId,
        excludeClientIntentId: clientIntentId,
      });
    } else {
      engine.broadcastEvent({ type: 'records_settled', sessionId });
    }
    if (engine.isStarted()) {
      void engine.reconcileSessionIds([sessionId]);
    }
    return {
      clientIntentId,
      outcome: 'settled',
      blockReason: body.block_reason ?? null,
      queueSuspended: body.queue_suspended,
      abortEpoch: body.abort_epoch,
    };
  } catch (err) {
    const latest = useSessionLedgerStore.getState();
    if (isAbortError(err)) {
      const { accepted } = latest.transitionOptimisticIntent(
        sessionId,
        clientIntentId,
        'superseded_or_aborted'
      );
      if (!accepted) {
        const current = latest.sessionsById[sessionId]?.optimistic.find(
          (it) => it.clientIntentId === clientIntentId
        );
        const st = current ? getIntentLifecycleState(current) : 'superseded_or_aborted';
        if (st === 'failed') {
          return {
            clientIntentId,
            outcome: 'failed',
            errorCode: current?.errorCode ?? 'reconcile_unconfirmed',
          };
        }
        if (st === 'settled') {
          return { clientIntentId, outcome: 'settled' };
        }
      }
      return { clientIntentId, outcome: 'superseded_or_aborted' };
    }

    // 连接中途断开（如服务端重启/网络瞬断）：释放存活锁后执行只读对账判明三态，绝不武断谎报失败
    inFlightRegistry.release(clientIntentId);
    const engine = getSessionSyncEngine();
    if (engine.isStarted()) {
      const reconStatus = await engine.reconcileSessionIdsWithStatus([sessionId]);
      const postEntry = useSessionLedgerStore.getState().sessionsById[sessionId];
      const postIntent = postEntry?.optimistic.find((it) => it.clientIntentId === clientIntentId);
      if (!postIntent) {
        return { clientIntentId, outcome: 'settled' };
      }
      if (!isIntentActive(postIntent)) {
        const st = getIntentLifecycleState(postIntent);
        if (st === 'failed') {
          return {
            clientIntentId,
            outcome: 'failed',
            errorCode: postIntent.errorCode ?? 'reconcile_unconfirmed',
          };
        }
        if (st === 'superseded_or_aborted') {
          return { clientIntentId, outcome: 'superseded_or_aborted' };
        }
        return { clientIntentId, outcome: 'settled' };
      }
      if (reconStatus === 'offline') {
        useSessionLedgerStore
          .getState()
          .applyReconcileCheckResult(sessionId, [clientIntentId], 'reconcile_offline');
        return { clientIntentId, outcome: 'reconcile_offline' };
      }
      useSessionLedgerStore
        .getState()
        .applyReconcileCheckResult(sessionId, [clientIntentId], 'confirmed_missing');
      return { clientIntentId, outcome: 'failed', errorCode: 'reconcile_unconfirmed' };
    }

    // 同步引擎未启动（例如隔离单测环境）：按网络错误收口，但严格尊重终态不可逆（若已 settled 则绝不误返 failed）
    const { accepted } = latest.transitionOptimisticIntent(sessionId, clientIntentId, 'failed', {
      errorCode: 'network_error',
    });
    if (!accepted) {
      const current = latest.sessionsById[sessionId]?.optimistic.find(
        (it) => it.clientIntentId === clientIntentId
      );
      const st = current ? getIntentLifecycleState(current) : 'settled';
      return {
        clientIntentId,
        outcome: st === 'superseded_or_aborted' ? 'superseded_or_aborted' : 'settled',
      };
    }
    return { clientIntentId, outcome: 'failed', errorCode: 'network_error' };
  } finally {
    inFlightRegistry.release(clientIntentId);
  }
}

export async function submitDecisionCard(params: {
  sessionId: string;
  text: string;
  source: 'card' | 'modal';
  recordId?: string;
  cardSessionId?: string | null;
  wait?: boolean;
}): Promise<SendCommandResult> {
  return sendSessionMessage({
    sessionId: params.sessionId,
    text: params.text,
    kind: 'decision_answer',
    source: params.source,
    recordId: params.recordId,
    cardSessionId: params.cardSessionId,
    wait: params.wait,
  });
}

export async function interruptSendSessionMessage(params: {
  sessionId: string;
  text: string;
  images?: string[];
  documents?: { name: string; data: string }[];
  skills?: string[];
  employees?: string[];
}): Promise<{
  ok: boolean;
  abortEpoch?: number;
  queueSuspended?: boolean;
  blockReason?: string | null;
  errorCode?: IntentErrorCode;
}> {
  const { sessionId, text, images = [], documents = [], skills = [], employees = [] } = params;
  // 先中止当前会话本地在途发送，防止旧请求后发覆盖
  abortSessionActiveIntents(sessionId);

  const store = useSessionLedgerStore.getState();
  const existing = store.sessionsById[sessionId];
  const now = Date.now();
  const clientIntentId = nextClientIntentId('int');
  const baselineRecordMaxSeq = existing?.watermark.recordMaxSeq ?? 0;

  store.addOptimisticIntent({
    clientIntentId,
    sessionId,
    kind: 'outbound',
    text: text.trim(),
    lifecycleState: 'queued_local',
    baselineRecordMaxSeq,
    baselineAbortEpoch: existing?.watermark.abortEpoch ?? 0,
    baselineServerBootId: existing?.watermark.serverBootId ?? store.serverBootId,
    source: 'composer',
    skills: skills.length ? [...skills] : undefined,
    employees: employees.length ? [...employees] : undefined,
    attachments: images.length + documents.length,
    createdAt: now,
    updatedAt: now,
  });
  const lock = inFlightRegistry.register({
    clientIntentId,
    sessionId,
    kind: 'outbound',
    startedAt: now,
  });
  store.transitionOptimisticIntent(sessionId, clientIntentId, 'in_flight', { nowMs: now });

  try {
    const res = await fetch(
      `${API_BASE_URL}/api/workbench/sessions/${encodeURIComponent(sessionId)}/interrupt-send`,
      {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        signal: lock.controller.signal,
        body: JSON.stringify({
          text,
          images,
          documents,
          skills,
          ...(employees.length ? { employees } : {}),
        }),
      }
    );
    if (!res.ok) {
      const { blockReason, errorKind, reasonCode } = await parseHttpErrorMeta(res);
      const errorCode = classifyHttpErrorCode(res.status, 'outbound', {
        errorKind,
        blockReason,
        reasonCode,
      });
      const latest = useSessionLedgerStore.getState();
      const { accepted } = latest.transitionOptimisticIntent(sessionId, clientIntentId, 'failed', {
        errorCode,
      });
      if (!accepted) {
        const current = latest.sessionsById[sessionId]?.optimistic.find(
          (it) => it.clientIntentId === clientIntentId
        );
        const st = current ? getIntentLifecycleState(current) : 'settled';
        return { ok: st === 'settled', blockReason };
      }
      return { ok: false, errorCode, blockReason };
    }
    const body = (await res.json()) as {
      abort_epoch?: number;
      queue_rev?: number;
      items?: LedgerQueuedItem[];
      queue_suspended?: boolean;
      block_reason?: string | null;
      effective_blocked_by_card?: boolean;
      head_is_card_answer?: boolean;
      server_boot_id?: string;
    };
    const latest = useSessionLedgerStore.getState();
    latest.transitionOptimisticIntent(sessionId, clientIntentId, 'settled');
    if (Array.isArray(body.items) || typeof body.queue_rev === 'number') {
      const currentQueueItems = latest.sessionsById[sessionId]?.queue.items ?? [];
      latest.applyQueueSnapshot(sessionId, {
        items: Array.isArray(body.items) ? body.items : currentQueueItems,
        queueRev: typeof body.queue_rev === 'number' ? body.queue_rev : undefined,
        abortEpoch: typeof body.abort_epoch === 'number' ? body.abort_epoch : undefined,
        queueSuspended: body.queue_suspended,
        blockReason: body.block_reason ?? null,
        effectiveBlockedByCard: body.effective_blocked_by_card,
        headIsCardAnswer: body.head_is_card_answer,
        serverBootId: body.server_boot_id ?? null,
        allowUnversioned: typeof body.queue_rev !== 'number',
      });
    }
    latest.applyRuntimeSnapshot(
      sessionId,
      {
        abortEpoch: body.abort_epoch,
        queueSuspended: body.queue_suspended,
        blockReason: body.block_reason ?? null,
      },
      { abortEpoch: body.abort_epoch, serverBootId: body.server_boot_id ?? null }
    );
    const engine = getSessionSyncEngine();
    if (engine.isStarted()) {
      void engine.reconcileSessionIds([sessionId]);
    }
    return {
      ok: true,
      abortEpoch: body.abort_epoch,
      queueSuspended: body.queue_suspended,
      blockReason: body.block_reason ?? null,
    };
  } catch (err) {
    if (isAbortError(err)) {
      useSessionLedgerStore
        .getState()
        .transitionOptimisticIntent(sessionId, clientIntentId, 'superseded_or_aborted');
      return { ok: false };
    }
    // P2-1：打断发送中途断连时同样走只读三态核对，避免网络瞬断谎报失败
    inFlightRegistry.release(clientIntentId);
    const engine = getSessionSyncEngine();
    if (engine.isStarted()) {
      const reconStatus = await engine.reconcileSessionIdsWithStatus([sessionId]);
      const postEntry = useSessionLedgerStore.getState().sessionsById[sessionId];
      const postIntent = postEntry?.optimistic.find((it) => it.clientIntentId === clientIntentId);
      if (!postIntent || getIntentLifecycleState(postIntent) === 'settled') {
        return { ok: true };
      }
      if (reconStatus === 'offline') {
        useSessionLedgerStore
          .getState()
          .applyReconcileCheckResult(sessionId, [clientIntentId], 'reconcile_offline');
        return { ok: false };
      }
      useSessionLedgerStore
        .getState()
        .applyReconcileCheckResult(sessionId, [clientIntentId], 'confirmed_missing');
      return { ok: false, errorCode: 'reconcile_unconfirmed' };
    }
    useSessionLedgerStore
      .getState()
      .transitionOptimisticIntent(sessionId, clientIntentId, 'failed', {
        errorCode: 'network_error',
      });
    return { ok: false, errorCode: 'network_error' };
  } finally {
    inFlightRegistry.release(clientIntentId);
  }
}

export async function enqueueSessionMessageCommand(params: {
  sessionId: string;
  text: string;
  images?: string[];
  documents?: { name: string; data: string }[];
  skills?: string[];
  employees?: string[];
}): Promise<LedgerQueuedItem | null> {
  const { sessionId, text, images = [], documents = [], skills = [], employees = [] } = params;
  const now = Date.now();
  const clientIntentId = nextClientIntentId('optimistic');
  const store = useSessionLedgerStore.getState();

  store.addOptimisticIntent({
    clientIntentId,
    sessionId,
    kind: 'queue_add',
    text: text.trim(),
    lifecycleState: 'queued_local',
    source: 'composer',
    skills: [...skills],
    ...(employees.length ? { employees: [...employees] } : {}),
    attachments: images.length + documents.length,
    createdAt: now,
    updatedAt: now,
  });
  const lock = inFlightRegistry.register({
    clientIntentId,
    sessionId,
    kind: 'queue_add',
    startedAt: now,
  });
  store.transitionOptimisticIntent(sessionId, clientIntentId, 'in_flight', { nowMs: now });

  try {
    const res = await fetch(
      `${API_BASE_URL}/api/workbench/sessions/${encodeURIComponent(sessionId)}/queue`,
      {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        signal: lock.controller.signal,
        body: JSON.stringify({
          text,
          images,
          documents,
          skills,
          ...(employees.length ? { employees } : {}),
        }),
      }
    );
    if (!res.ok) {
      const errorCode = classifyHttpErrorCode(res.status, 'queue_add');
      useSessionLedgerStore
        .getState()
        .transitionOptimisticIntent(sessionId, clientIntentId, 'failed', { errorCode });
      throw new Error(errorCode);
    }
    const data = (await res.json()) as {
      item: LedgerQueuedItem;
      items?: LedgerQueuedItem[];
      queue_rev?: number;
      abort_epoch?: number;
      queue_suspended?: boolean;
      block_reason?: string | null;
      effective_blocked_by_card?: boolean;
      head_is_card_answer?: boolean;
      server_boot_id?: string;
    };
    const latest = useSessionLedgerStore.getState();
    const existingAfterResp = latest.sessionsById[sessionId]?.optimistic.find(
      (it) => it.clientIntentId === clientIntentId
    );
    const wasCancelledLocally =
      cancelledOptimisticQueueIds.has(clientIntentId) ||
      (existingAfterResp ? getIntentLifecycleState(existingAfterResp) === 'superseded_or_aborted' : false);
    if (wasCancelledLocally) {
      cancelledOptimisticQueueIds.delete(clientIntentId);
      if (data.item?.id) {
        void fetch(
          `${API_BASE_URL}/api/workbench/sessions/${encodeURIComponent(sessionId)}/queue/${encodeURIComponent(data.item.id)}`,
          { method: 'DELETE' }
        )
          .then(async (delRes) => {
            if (!delRes.ok) return;
            const delData = (await delRes.json()) as {
              items?: LedgerQueuedItem[];
              queue_rev?: number;
              abort_epoch?: number;
              queue_suspended?: boolean;
              block_reason?: string | null;
              effective_blocked_by_card?: boolean;
              head_is_card_answer?: boolean;
              server_boot_id?: string;
            };
            useSessionLedgerStore.getState().applyQueueSnapshot(sessionId, {
              items: delData.items ?? [],
              queueRev: typeof delData.queue_rev === 'number' ? delData.queue_rev : undefined,
              abortEpoch: typeof delData.abort_epoch === 'number' ? delData.abort_epoch : undefined,
              queueSuspended: delData.queue_suspended,
              blockReason: delData.block_reason,
              effectiveBlockedByCard: delData.effective_blocked_by_card,
              headIsCardAnswer: delData.head_is_card_answer,
              serverBootId: delData.server_boot_id ?? null,
              allowUnversioned: typeof delData.queue_rev !== 'number',
            });
            getSessionSyncEngine().broadcastEvent({ type: 'queue_updated', sessionId });
          })
          .catch(() => {
            /* ignore catch-up delete network failure */
          });
      }
      return null;
    }
    latest.transitionOptimisticIntent(sessionId, clientIntentId, 'settled', {
      acceptedQueueItemId: data.item?.id,
    });
    latest.applyQueueSnapshot(sessionId, {
      items: data.items ?? [],
      queueRev: typeof data.queue_rev === 'number' ? data.queue_rev : undefined,
      abortEpoch: typeof data.abort_epoch === 'number' ? data.abort_epoch : undefined,
      queueSuspended: data.queue_suspended,
      blockReason: data.block_reason,
      effectiveBlockedByCard: data.effective_blocked_by_card,
      headIsCardAnswer: data.head_is_card_answer,
      serverBootId: data.server_boot_id ?? null,
      allowUnversioned: typeof data.queue_rev !== 'number',
    });
    getSessionSyncEngine().broadcastEvent({ type: 'queue_updated', sessionId });
    return data.item ?? null;
  } catch (err) {
    if (cancelledOptimisticQueueIds.has(clientIntentId) || isAbortError(err)) {
      cancelledOptimisticQueueIds.delete(clientIntentId);
      useSessionLedgerStore
        .getState()
        .transitionOptimisticIntent(sessionId, clientIntentId, 'superseded_or_aborted');
      return null;
    }
    const latest = useSessionLedgerStore.getState();
    const existing = latest.sessionsById[sessionId]?.optimistic.find(
      (it) => it.clientIntentId === clientIntentId
    );
    if (existing && isIntentActive(existing)) {
      latest.transitionOptimisticIntent(sessionId, clientIntentId, 'failed', {
        errorCode: 'queue_add_failed',
      });
    }
    throw err;
  } finally {
    inFlightRegistry.release(clientIntentId);
  }
}

export async function removeSessionQueueItemCommand(
  sessionId: string,
  itemId: string
): Promise<boolean> {
  if (!sessionId || !itemId) return false;
  if (itemId.startsWith('optimistic-')) {
    cancelledOptimisticQueueIds.add(itemId);
    useSessionLedgerStore
      .getState()
      .transitionOptimisticIntent(sessionId, itemId, 'superseded_or_aborted');
    const inflight = inFlightRegistry.get(itemId);
    if (inflight) {
      try {
        inflight.controller.abort();
      } catch {
        /* ignore abort errors */
      }
      inFlightRegistry.release(itemId);
    }
    return true;
  }
  const now = Date.now();
  const clientIntentId = nextClientIntentId('optimistic-del');
  const store = useSessionLedgerStore.getState();

  store.addOptimisticIntent({
    clientIntentId,
    sessionId,
    kind: 'queue_delete',
    text: '',
    lifecycleState: 'queued_local',
    targetItemId: itemId,
    source: 'composer',
    createdAt: now,
    updatedAt: now,
  });
  const lock = inFlightRegistry.register({
    clientIntentId,
    sessionId,
    kind: 'queue_delete',
    startedAt: now,
  });
  store.transitionOptimisticIntent(sessionId, clientIntentId, 'in_flight', { nowMs: now });

  try {
    const res = await fetch(
      `${API_BASE_URL}/api/workbench/sessions/${encodeURIComponent(sessionId)}/queue/${encodeURIComponent(itemId)}`,
      { method: 'DELETE', signal: lock.controller.signal }
    );
    if (!res.ok) {
      useSessionLedgerStore
        .getState()
        .transitionOptimisticIntent(sessionId, clientIntentId, 'failed', {
          errorCode: 'queue_delete_failed',
        });
      return false;
    }
    const data = (await res.json()) as {
      items?: LedgerQueuedItem[];
      queue_rev?: number;
      abort_epoch?: number;
      queue_suspended?: boolean;
      block_reason?: string | null;
      effective_blocked_by_card?: boolean;
      head_is_card_answer?: boolean;
      server_boot_id?: string;
    };
    const latest = useSessionLedgerStore.getState();
    latest.transitionOptimisticIntent(sessionId, clientIntentId, 'settled');
    latest.applyQueueSnapshot(sessionId, {
      items: data.items ?? [],
      queueRev: typeof data.queue_rev === 'number' ? data.queue_rev : undefined,
      abortEpoch: typeof data.abort_epoch === 'number' ? data.abort_epoch : undefined,
      queueSuspended: data.queue_suspended,
      blockReason: data.block_reason,
      effectiveBlockedByCard: data.effective_blocked_by_card,
      headIsCardAnswer: data.head_is_card_answer,
      serverBootId: data.server_boot_id ?? null,
      allowUnversioned: typeof data.queue_rev !== 'number',
    });
    getSessionSyncEngine().broadcastEvent({ type: 'queue_updated', sessionId });
    return true;
  } catch {
    useSessionLedgerStore
      .getState()
      .transitionOptimisticIntent(sessionId, clientIntentId, 'failed', {
        errorCode: 'queue_delete_failed',
      });
    return false;
  } finally {
    inFlightRegistry.release(clientIntentId);
  }
}

export async function reorderSessionQueueCommand(
  sessionId: string,
  orderedItems: LedgerQueuedItem[]
): Promise<boolean> {
  if (!sessionId) return false;
  const now = Date.now();
  const clientIntentId = nextClientIntentId('optimistic-reorder');
  const store = useSessionLedgerStore.getState();

  // Gate 3 合规：通过 OptimisticIntent 投影重排预览，严禁 allowUnversioned: true 直写权威 queue 切片
  store.addOptimisticIntent({
    clientIntentId,
    sessionId,
    kind: 'queue_reorder',
    text: '',
    lifecycleState: 'queued_local',
    reorderedItemIds: orderedItems.map((it) => it.id),
    source: 'composer',
    createdAt: now,
    updatedAt: now,
  });
  const lock = inFlightRegistry.register({
    clientIntentId,
    sessionId,
    kind: 'queue_reorder',
    startedAt: now,
  });
  store.transitionOptimisticIntent(sessionId, clientIntentId, 'in_flight', { nowMs: now });

  try {
    const res = await fetch(
      `${API_BASE_URL}/api/workbench/sessions/${encodeURIComponent(sessionId)}/queue`,
      {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        signal: lock.controller.signal,
        body: JSON.stringify({ item_ids: orderedItems.map((it) => it.id) }),
      }
    );
    if (!res.ok) {
      useSessionLedgerStore
        .getState()
        .transitionOptimisticIntent(sessionId, clientIntentId, 'failed', {
          errorCode: 'queue_reorder_failed',
        });
      return false;
    }
    const data = (await res.json()) as {
      items?: LedgerQueuedItem[];
      queue_rev?: number;
      abort_epoch?: number;
      queue_suspended?: boolean;
      block_reason?: string | null;
      effective_blocked_by_card?: boolean;
      head_is_card_answer?: boolean;
      server_boot_id?: string;
    };
    const latest = useSessionLedgerStore.getState();
    latest.transitionOptimisticIntent(sessionId, clientIntentId, 'settled');
    latest.applyQueueSnapshot(sessionId, {
      items: data.items ?? [],
      queueRev: typeof data.queue_rev === 'number' ? data.queue_rev : undefined,
      abortEpoch: typeof data.abort_epoch === 'number' ? data.abort_epoch : undefined,
      queueSuspended: data.queue_suspended,
      blockReason: data.block_reason,
      effectiveBlockedByCard: data.effective_blocked_by_card,
      headIsCardAnswer: data.head_is_card_answer,
      serverBootId: data.server_boot_id ?? null,
      allowUnversioned: typeof data.queue_rev !== 'number',
    });
    getSessionSyncEngine().broadcastEvent({ type: 'queue_updated', sessionId });
    return true;
  } catch {
    useSessionLedgerStore
      .getState()
      .transitionOptimisticIntent(sessionId, clientIntentId, 'failed', {
        errorCode: 'queue_reorder_failed',
      });
    return false;
  } finally {
    inFlightRegistry.release(clientIntentId);
  }
}

/**
 * 显式恢复因故障熔断或挂起而暂停的会话队列（POST /api/workbench/sessions/{sid}/queue/resume）。
 * 失败统一映射结构化错误码 queue_resume_failed，严禁写入面向界面的自然语言字符串。
 */
export async function resumeSessionQueueCommand(sessionId: string): Promise<boolean> {
  if (!sessionId) return false;
  if (inFlightRegistry.hasAliveForSession(sessionId, 'queue_resume')) return false;

  const now = Date.now();
  const clientIntentId = nextClientIntentId('optimistic-resume');
  const store = useSessionLedgerStore.getState();

  const existingOptimistic = store.sessionsById[sessionId]?.optimistic ?? [];
  for (const it of existingOptimistic) {
    if (it.kind === 'queue_resume' && getIntentLifecycleState(it) === 'failed') {
      store.dismissFailedIntent(sessionId, it.clientIntentId);
    }
  }

  store.addOptimisticIntent({
    clientIntentId,
    sessionId,
    kind: 'queue_resume',
    text: '',
    lifecycleState: 'queued_local',
    source: 'composer',
    createdAt: now,
    updatedAt: now,
  });
  const lock = inFlightRegistry.register({
    clientIntentId,
    sessionId,
    kind: 'queue_resume',
    startedAt: now,
  });
  store.transitionOptimisticIntent(sessionId, clientIntentId, 'in_flight', { nowMs: now });

  try {
    const res = await fetch(
      `${API_BASE_URL}/api/workbench/sessions/${encodeURIComponent(sessionId)}/queue/resume`,
      { method: 'POST', signal: lock.controller.signal }
    );
    if (!res.ok) {
      useSessionLedgerStore
        .getState()
        .transitionOptimisticIntent(sessionId, clientIntentId, 'failed', {
          errorCode: 'queue_resume_failed',
        });
      return false;
    }
    const data = (await res.json()) as {
      items?: LedgerQueuedItem[];
      queue_rev?: number;
      abort_epoch?: number;
      queue_suspended?: boolean;
      block_reason?: string | null;
      effective_blocked_by_card?: boolean;
      head_is_card_answer?: boolean;
      server_boot_id?: string;
    };
    const latest = useSessionLedgerStore.getState();
    latest.transitionOptimisticIntent(sessionId, clientIntentId, 'settled');
    latest.applyQueueSnapshot(sessionId, {
      items: data.items ?? [],
      queueRev: typeof data.queue_rev === 'number' ? data.queue_rev : undefined,
      abortEpoch: typeof data.abort_epoch === 'number' ? data.abort_epoch : undefined,
      queueSuspended: data.queue_suspended ?? false,
      blockReason: data.block_reason ?? null,
      effectiveBlockedByCard: data.effective_blocked_by_card,
      headIsCardAnswer: data.head_is_card_answer,
      serverBootId: data.server_boot_id ?? null,
      allowUnversioned: typeof data.queue_rev !== 'number',
    });
    getSessionSyncEngine().broadcastEvent({ type: 'queue_updated', sessionId });
    return true;
  } catch {
    useSessionLedgerStore
      .getState()
      .transitionOptimisticIntent(sessionId, clientIntentId, 'failed', {
        errorCode: 'queue_resume_failed',
      });
    return false;
  } finally {
    inFlightRegistry.release(clientIntentId);
  }
}

/**
 * R3-C2 一键只读核对出口（含防重入锁）：
 * 1. 对账后记录流或队列已匹配 -> 自动转 settled 静默收口；
 * 2. 只读对账 200 成功但服务端仍未出现 -> 转 failed（reconcile_unconfirmed），保留草稿/解锁拍板卡；
 * 3. 只读对账本身断连/超时 -> 升格 P2 offline_reconciling，严禁谎报失败。
 */
export async function checkStalledIntents(
  sessionId: string
): Promise<'settled' | 'confirmed_missing' | 'reconcile_offline' | 'noop'> {
  const store = useSessionLedgerStore.getState();
  const entry = store.sessionsById[sessionId];
  if (!entry || entry.checkingStalled) return 'noop';

  const stalledIds = entry.optimistic
    .filter((it) => getIntentLifecycleState(it) === 'stalled_checkable')
    .map((it) => it.clientIntentId);
  if (stalledIds.length === 0) return 'noop';

  store.setCheckingStalled(sessionId, true);
  try {
    const status = await getSessionSyncEngine().reconcileSessionIdsWithStatus([sessionId]);
    const latest = useSessionLedgerStore.getState();
    const postEntry = latest.sessionsById[sessionId];
    if (!postEntry) return 'settled';

    const remainingIds = stalledIds.filter((id) => {
      const found = postEntry.optimistic.find((it) => it.clientIntentId === id);
      return Boolean(found && isIntentActive(found));
    });

    if (remainingIds.length === 0) {
      latest.setCheckingStalled(sessionId, false);
      return 'settled';
    }

    if (status === 'offline') {
      latest.applyReconcileCheckResult(sessionId, remainingIds, 'reconcile_offline');
      return 'reconcile_offline';
    }

    // 只读对账明确成功，但服务端既无落盘记录也无排队条目 -> 中止旧连接并证实未收到（P0-2）
    for (const id of remainingIds) {
      try {
        inFlightRegistry.get(id)?.controller.abort();
      } catch {
        /* ignore abort errors */
      }
      inFlightRegistry.release(id);
    }
    latest.applyReconcileCheckResult(sessionId, remainingIds, 'confirmed_missing');
    return 'confirmed_missing';
  } finally {
    useSessionLedgerStore.getState().setCheckingStalled(sessionId, false);
  }
}

/**
 * 用户点击“停止”或主动中止会话时，统一中止本地存活锁并将直发/拍板意图收口为 superseded_or_aborted。
 */
export function abortSessionActiveIntents(sessionId: string): void {
  if (!sessionId) return;
  inFlightRegistry.abortSession(sessionId);
  const store = useSessionLedgerStore.getState();
  const entry = store.sessionsById[sessionId];
  if (!entry) return;
  const now = Date.now();
  for (const it of entry.optimistic) {
    if (!isIntentActive(it)) continue;
    if (it.kind !== 'outbound' && it.kind !== 'decision_answer') continue;
    store.transitionOptimisticIntent(sessionId, it.clientIntentId, 'superseded_or_aborted', {
      nowMs: now,
    });
  }
}
