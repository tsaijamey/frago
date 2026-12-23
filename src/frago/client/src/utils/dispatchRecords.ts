/**
 * dispatchRecords — 会话流内「派遣过程卡片」的确定性提取与格式化工具（PM-RELEASE-20261223-DISPATCH-CARD-AND-STATE-1）。
 *
 * 严格遵循共享契约 §3.3.4：
 * - 严禁对自然语言讨论正文做模糊正则匹配；
 * - 仅接受三种确定性锚点：
 *   1) 后端 UnifiedRecord 附带的结构化 `payload.dispatch_job_id`；
 *   2) `tool.call`/`tool.result` 的 `call_id` 精确命中后端权威投影的 `caller_tool_call_id`；
 *   3) 主会话 `tool.result.payload.body` 中确定性 CLI 回执标记 `[dispatched] ... job_id=disp-...`。
 */

import type { WorkbenchRecord } from '@/hooks/useWorkbenchRecords';
import type { DispatchKind, DispatchMode, DispatchRunProjection } from '@/ontology/runtime';
import { splitAllLeadingBlocks } from '@/utils/asyncCallbackBlocks';

const DISPATCHED_RECEIPT_RE = /\[dispatched\][^\n]*?\bjob_id=(disp-[A-Za-z0-9_-]+)/;
const RECEIPT_ATTR_RE = /\b(session_id|target_session_id|employee|employee_id|mode|kind|harness|model|label)=([^\s\]"']+)/g;

/**
 * 确定性提取一条记录关联的 dispatch job_id（找不到返回 null）。
 * 绝不扫描 user.say / agent.say 自然语言正文。
 */
export function resolveDispatchJobId(
  record: WorkbenchRecord,
  itemsByCallId?: ReadonlyMap<string, DispatchRunProjection>
): string | null {
  if (record.agent_path.length > 0) return null;
  if (record.kind !== 'tool.call' && record.kind !== 'tool.result') return null;

  const p = record.payload;
  if (typeof p.dispatch_job_id === 'string' && p.dispatch_job_id.trim()) {
    return p.dispatch_job_id.trim();
  }

  const callId = typeof p.call_id === 'string' ? p.call_id.trim() : '';
  if (callId && itemsByCallId) {
    const matched = itemsByCallId.get(callId);
    if (matched?.job_id) return matched.job_id;
  }

  if (record.kind === 'tool.result' && typeof p.body === 'string' && p.body.includes('[dispatched]')) {
    const m = DISPATCHED_RECEIPT_RE.exec(p.body);
    if (m?.[1]) return m[1];
  }

  return null;
}

/**
 * 在权威 DispatchRunProjection 尚未到达时，仅基于 `[dispatched] job_id=disp-...` 确定性回执构造只读降级存根，
 * 待后端 `/dispatches` 投影到达后自动以权威态无损接管。
 */
export function buildFallbackDispatchFromRecord(
  record: WorkbenchRecord,
  jobId: string
): DispatchRunProjection {
  const body =
    record.kind === 'tool.result' && typeof record.payload.body === 'string'
      ? record.payload.body
      : '';
  const attrs: Record<string, string> = {};
  if (body) {
    const line = body.split(/\r?\n/).find((l) => l.includes(jobId)) ?? body;
    let m: RegExpExecArray | null;
    RECEIPT_ATTR_RE.lastIndex = 0;
    while ((m = RECEIPT_ATTR_RE.exec(line)) !== null) {
      attrs[m[1]] = m[2];
    }
  }

  const empId = attrs.employee_id || attrs.employee || null;
  const cloneLabel = attrs.label || null;
  const rawMode = attrs.mode || '';
  const rawKind = attrs.kind || '';
  const kind: DispatchKind =
    rawKind === 'clone' || cloneLabel
      ? 'clone'
      : rawKind === 'employee' || empId
        ? 'employee'
        : rawKind === 'drive_send'
          ? 'drive_send'
          : 'worker';
  const mode: DispatchMode =
    rawMode === 'ask' ||
    rawMode === 'invoke' ||
    rawMode === 'clone' ||
    rawMode === 'clone_resume' ||
    rawMode === 'resume' ||
    rawMode === 'send'
      ? rawMode
      : kind === 'clone'
        ? 'clone'
        : kind === 'employee'
          ? 'invoke'
          : 'new';
  const targetSid = attrs.target_session_id || attrs.session_id || null;
  const isoTs = record.ts ? new Date(record.ts).toISOString() : '';

  return {
    job_id: jobId,
    caller_session_id: record.session_id,
    target_session_id: targetSid,
    launch_handle: null,
    session_jump_ready: Boolean(targetSid),
    kind,
    mode,
    employee_id: empId,
    employee_title: empId,
    clone_label: cloneLabel,
    clone_depth: kind === 'clone' ? 1 : null,
    target_turn_seq: null,
    harness: attrs.harness || '',
    profile_id: null,
    profile_name: null,
    model: attrs.model || null,
    model_source: attrs.model ? 'explicit' : 'unknown',
    prompt_source: 'inline',
    prompt_file: null,
    user_prompt: '',
    task_summary: '',
    expects_callback: true,
    state: 'running',
    awaiting_callback: true,
    execution_outcome: null,
    wait_disposition: null,
    delivery_state: null,
    blocked_reason: null,
    report_file: null,
    cwd: null,
    caller_tool_call_id: typeof record.payload.call_id === 'string' ? record.payload.call_id : null,
    created_at: isoTs,
    claimed_at: null,
    execution_completed_at: null,
    callback_delivered_at: null,
    updated_at: isoTs,
  };
}

/**
 * 根据记录与权威派遣投影映射解析该记录对应的完整 DispatchRunProjection。
 * 若记录本身并非确定性派遣动作则返回 null。
 */
export function resolveDispatchProjectionForRecord(
  record: WorkbenchRecord,
  itemsByJobId?: ReadonlyMap<string, DispatchRunProjection>,
  itemsByCallId?: ReadonlyMap<string, DispatchRunProjection>
): DispatchRunProjection | null {
  const jobId = resolveDispatchJobId(record, itemsByCallId);
  if (!jobId) return null;
  const authoritative = itemsByJobId?.get(jobId);
  if (authoritative) return authoritative;
  // 若仅存在于 tool.call（尚未收到 tool.result）且权威投影未命中，不凭空伪造
  if (record.kind === 'tool.result') {
    return buildFallbackDispatchFromRecord(record, jobId);
  }
  return null;
}

/** 将后端底层 harness 标识格式化为人类可读短名。 */
export function formatHarnessDisplayName(harness: string | null | undefined): string {
  const raw = (harness ?? '').trim();
  if (!raw) return 'AGY';
  const lower = raw.toLowerCase();
  if (lower === 'agy' || lower === 'antigravity') return 'AGY';
  if (lower === 'claude' || lower === 'claude-code' || lower === 'claude_code') return 'Claude Code';
  if (lower === 'codex') return 'Codex';
  if (lower === 'opencode' || lower === 'open-code') return 'OpenCode';
  if (lower === 'coreagent' || lower === 'core-agent' || lower === 'core') return 'CoreAgent';
  return raw;
}

/** 将模型 ID 格式化为紧凑易读短名（缺失时返回 fallbackDefault，绝不留空或吐 None）。 */
export function formatModelDisplayName(
  model: string | null | undefined,
  fallbackDefault = '默认模型'
): string {
  const raw = (model ?? '').trim();
  if (!raw || raw.toLowerCase() === 'none' || raw.toLowerCase() === 'null') {
    return fallbackDefault;
  }
  const lower = raw.toLowerCase();
  // 常见模型可读短名规整
  if (lower.startsWith('gemini-')) {
    const parts = raw
      .replace(/-(xhigh|high|medium|low|preview|latest|exp)$/i, '')
      .split(/[-_]+/)
      .filter(Boolean)
      .map((seg) => (seg.toLowerCase() === 'pro' ? 'Pro' : seg[0].toUpperCase() + seg.slice(1)));
    return parts.join(' ');
  }
  if (lower.startsWith('gpt-')) {
    return raw.replace(/^gpt-/i, 'GPT-');
  }
  if (lower.startsWith('claude-')) {
    const cleaned = raw
      .replace(/^claude-/i, 'Claude ')
      .replace(/-(\d+)-(\d+)$/, ' $1.$2')
      .replace(/-/g, ' ');
    return cleaned.replace(/\b([a-z])/g, (m) => m.toUpperCase());
  }
  if (lower.startsWith('deepseek-')) {
    const rest = raw.slice('deepseek-'.length).replace(/-/g, ' ');
    return `DeepSeek ${rest.replace(/\b([a-z])/g, (m) => m.toUpperCase())}`;
  }
  return raw;
}

/** 从绝对路径提取安全文件名，供 Prompt 文件胶囊展示。 */
export function dispatchPromptFileName(promptFile: string | null | undefined): string {
  if (!promptFile) return '';
  const norm = promptFile.replace(/\\/g, '/').replace(/\/+$/, '');
  const idx = norm.lastIndexOf('/');
  return idx >= 0 ? norm.slice(idx + 1) : norm;
}

/** 格式化派遣耗时（运行中按当前时间算，完结后按完结/回传时间冻结）。 */
export function formatDispatchDuration(
  createdAt: string | null | undefined,
  endedAt: string | null | undefined,
  nowMs = Date.now()
): string {
  if (!createdAt) return '';
  const start = Date.parse(createdAt);
  if (!Number.isFinite(start)) return '';
  const end = endedAt ? Date.parse(endedAt) : nowMs;
  const diffSec = Math.max(0, Math.floor(((Number.isFinite(end) ? end : nowMs) - start) / 1000));
  if (diffSec < 60) return `${diffSec}s`;
  const mins = Math.floor(diffSec / 60);
  const secs = diffSec % 60;
  if (mins < 60) return `${mins}m ${String(secs).padStart(2, '0')}s`;
  const hours = Math.floor(mins / 60);
  const remMins = mins % 60;
  return `${hours}h ${String(remMins).padStart(2, '0')}m`;
}

/** 在当前记录流中查找与指定 jobId 配对的 `<frago-async-callback>` 记录 ID（供「定位回传 ↓」使用）。 */
export function findCallbackRecordIdForJob(
  jobId: string,
  records: readonly WorkbenchRecord[]
): string | null {
  const target = jobId.trim();
  if (!target) return null;
  for (const r of records) {
    const raw =
      r.kind === 'user.say' && typeof r.payload.text === 'string'
        ? r.payload.text
        : r.kind === 'context.inject' && typeof r.payload.body === 'string'
          ? r.payload.body
          : '';
    if (!raw || !raw.includes('<frago-async-callback')) continue;
    const { callbacks } = splitAllLeadingBlocks(raw);
    if (callbacks.some((cb) => cb.jobId === target)) {
      return r.id;
    }
  }
  return null;
}
