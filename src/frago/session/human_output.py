"""后端本体统一「人类输出（HumanOutput）」核心引擎与独立旁挂存储。

遵循 ``PM-RELEASE-20270102-ONTOLOGY-HUMAN-OUTPUT-1``（本体 v1.11.0）：
1. **原始会话零侵入**：绝不修改任何内核的原始会话记录文件，映射独立旁挂在
   ``get_session_base_dir()/<family>/<session_id>/human-outputs.jsonl``（与
   ``observer-slots.json`` 同级隔离），维护单调递增会话水标 ``human_output_rev``。
2. **结构化载荷零吞损**：送转译模型前先确定性剥离并保全 ``answer-needed-by-human`` /
   ``decision-card`` 围栏与 ``frago_ui_component`` JSON 块；全量核验并补回原稿中的
   飞书 ``<at>`` 标签集合；确定性提取只读 ``artifact_refs`` 供 WebUI 一键预览文件。
3. **三级降级回退链**：L1 命中同 ``(session_id, turn_marker, raw_sha256)`` 缓存直返；
   L2 走 ``frago-core ask --role observer --instructions human_output.md`` 无状态单轮转译；
   L3 未绑角色、旧版无 ``ask``、超时或护栏拒收时静默降级 ``fallback_raw``，绝不阻塞消息送达。
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import re
import subprocess
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from frago.channels.feishu_at import FEISHU_AT_TAG_RE
from frago.decision_inbox.card_parser import split_text_and_decision_card
from frago.ontology.contracts import ontological_action
from frago.ontology.introspection import get_default_introspector
from frago.ontology.runtime import (
    HUMAN_OUTPUT_POLICY_DEFAULTS,
    HUMAN_OUTPUT_REASON_CODES,
    HUMAN_OUTPUT_STATUSES,
    HumanOutputReasonCode,
    TurnHumanOutputState,
    build_synthesize_human_output_contract,
)
from frago.session.ask import clean_record_text, redact_secrets

logger = logging.getLogger(__name__)

HUMAN_OUTPUTS_FILENAME = "human-outputs.jsonl"
HUMAN_OUTPUT_INSTRUCTIONS_FILE = "human_output.md"
HUMAN_OUTPUT_MODEL_ROLE = str(HUMAN_OUTPUT_POLICY_DEFAULTS["model_role"])
HUMAN_OUTPUT_DEFAULT_MAX_TURNS = int(HUMAN_OUTPUT_POLICY_DEFAULTS["recent_turns_window"])
HUMAN_OUTPUT_MIN_RAW_CHARS = int(HUMAN_OUTPUT_POLICY_DEFAULTS["min_raw_chars_threshold"])
HUMAN_OUTPUT_OUTBOUND_WAIT_S = float(HUMAN_OUTPUT_POLICY_DEFAULTS["outbound_wait_timeout_seconds"])
HUMAN_OUTPUT_BACKGROUND_TIMEOUT_S = float(HUMAN_OUTPUT_POLICY_DEFAULTS["background_timeout_seconds"])
HUMAN_OUTPUT_MAX_CONTEXT_CHARS = 12_000
HUMAN_OUTPUT_MAX_TOKENS = 1_500

# 五大家族目录映射（与 session_observer._FAMILY_DIR 同源并兼容规范内核别名）。
_FAMILY_DIR_MAP: dict[str, str] = {
    "claude": "claude",
    "claude-code": "claude",
    "claude_code": "claude",
    "opencode": "opencode",
    "codex": "codex",
    "coreagent": "coreagent",
    "agy": "agy",
}

_SYNTHESIZE_HUMAN_OUTPUT_CONTRACT = build_synthesize_human_output_contract(
    get_default_introspector()
)

# 内嵌 UI 组件围栏块（如 frago_ui_component: "image-grid"）
_UI_COMPONENT_FENCE_RE = re.compile(
    r"```(?:json)?\s*\n\s*\{[\s\S]*?\"frago_ui_component\"[\s\S]*?\}\s*\n```",
    re.IGNORECASE,
)

# Markdown file:// 链接（含可选尖括号与 #L 行号锚点）
_FILE_LINK_RE = re.compile(
    r"\[([^\]]+)\]\(\s*<?file://([^>\s)#]+)(?:#L(\d+)(?:-L?\d+)?)?>?\s*\)",
    re.IGNORECASE,
)

# 技术噪声检测（用于 ≤140 字短回复的技术噪声例外）
_CODE_FENCE_RE = re.compile(r"```")
_STACK_TRACE_RE = re.compile(
    r"(?:Traceback \(most recent call last\)|File \"[^\"]+\", line \d+|^\s+at\s+\S+\([^)]*\)|\b(?:Error|Exception|AssertionError|TypeError|ValueError|RuntimeError|KeyError|SyntaxError):\s+\S+)",
    re.MULTILINE,
)
_BARE_JSON_OBJ_RE = re.compile(r"\{[^{}]{8,}?\"[A-Za-z0-9_.-]+\"\s*:[^{}]{1,}\}")
_ABS_PATH_RE = re.compile(
    r"(?:(?:/Users/|/home/|/workspace/|/var/|/etc/|/opt/|/usr/|/tmp/)[^\s`'\"<>()\[\]]+|[A-Za-z]:\\[^\s`'\"<>()\[\]]+)"
)

# 输出脱敏与防私密路径泄漏护栏
_PRIVATE_LOCAL_PATH_RE = re.compile(
    r"(?:file://[^\s)>]+|/(?:Users|home)/[^/\s`'\"<>()\[\]]+/[^\s`'\"<>()\[\]]+)",
    re.IGNORECASE,
)
_SECRET_LEAK_RE = re.compile(
    r"(?:\bsk-[A-Za-z0-9_-]{16,}\b|\bghp_[A-Za-z0-9]{20,}\b|\bBearer\s+[A-Za-z0-9._~+/=-]{20,}|app_secret\s*[:=]\s*['\"]?[A-Za-z0-9_-]{12,})",
    re.IGNORECASE,
)

_STORE_LOCKS_GUARD = threading.Lock()
_STORE_LOCKS: dict[str, threading.Lock] = {}
_ASK_SUPPORT_LOCK = threading.Lock()
_ASK_SUPPORT_CACHE: dict[str, tuple[float, int, bool]] = {}


def _store_lock_for(session_id: str) -> threading.Lock:
    with _STORE_LOCKS_GUARD:
        lock = _STORE_LOCKS.get(session_id)
        if lock is None:
            lock = threading.Lock()
            _STORE_LOCKS[session_id] = lock
        return lock


def normalize_family_dir(family: str) -> str:
    """将内核家族名归一化为会话旁挂目录名。"""
    key = str(family or "").strip().lower()
    if key in _FAMILY_DIR_MAP:
        return _FAMILY_DIR_MAP[key]
    raise ValueError(f"Unsupported session family for HumanOutput: {family!r}")


def human_output_session_dir(
    session_id: str,
    family: str,
    *,
    base_dir: Path | None = None,
) -> Path:
    """返回指定会话的独立旁挂目录（与 ``observer-slots.json`` 同级）。"""
    if base_dir is not None:
        return Path(base_dir) / normalize_family_dir(family) / session_id
    from frago.session.storage import get_session_base_dir

    return get_session_base_dir() / normalize_family_dir(family) / session_id


def human_output_file(
    session_id: str,
    family: str,
    *,
    base_dir: Path | None = None,
) -> Path:
    return human_output_session_dir(session_id, family, base_dir=base_dir) / HUMAN_OUTPUTS_FILENAME


def compute_raw_sha256(raw_text: str) -> str:
    return hashlib.sha256((raw_text or "").encode("utf-8")).hexdigest()


def load_human_output_policy() -> dict[str, Any]:
    """从后端权威本体 ``frago.json`` 读取 ``HumanOutputPolicy``（缺失时回落默认值）。"""
    policy = dict(HUMAN_OUTPUT_POLICY_DEFAULTS)
    try:
        spec = get_default_introspector().get_domain_class("HumanOutputPolicy")
        if isinstance(spec, Mapping):
            for key in (
                "policy_version",
                "enabled",
                "eligible_audiences",
                "excluded_origins",
                "min_raw_chars_threshold",
                "recent_turns_window",
                "outbound_wait_timeout_seconds",
                "background_timeout_seconds",
                "model_role",
            ):
                if key in spec and spec[key] is not None:
                    policy[key] = spec[key]
    except Exception:  # noqa: BLE001
        logger.debug("Falling back to default HumanOutputPolicy", exc_info=True)
    return policy


# ── 结构化载荷剥离与确定性保真护栏 ──────────────────────────────────────────


@dataclass(frozen=True)
class StrippedProtocolPayload:
    """剥离协议围栏与 UI 组件块后的纯业务正文及被保全的结构化载荷。"""

    pure_prose: str
    decision_card: dict[str, Any] | None
    ui_component_blocks: tuple[str, ...]
    artifact_refs: tuple[dict[str, Any], ...]
    feishu_at_tags: tuple[str, ...]


def extract_artifact_refs(raw_text: str) -> list[dict[str, Any]]:
    """确定性从原稿提取 ``[label](file:///...)`` 文件引用列表（零模型生成）。"""
    refs: list[dict[str, Any]] = []
    seen: set[tuple[str, int | None]] = set()
    for match in _FILE_LINK_RE.finditer(raw_text or ""):
        label = (match.group(1) or "").strip()
        raw_path = (match.group(2) or "").strip()
        line_str = match.group(3)
        if not raw_path:
            continue
        line_no = int(line_str) if line_str and line_str.isdigit() else None
        key = (raw_path, line_no)
        if key in seen:
            continue
        seen.add(key)
        item: dict[str, Any] = {
            "label": label or Path(raw_path).name or raw_path,
            "path": raw_path,
        }
        if line_no is not None:
            item["line"] = line_no
        refs.append(item)
    return refs


def _extract_feishu_at_id(tag: str) -> str:
    m = FEISHU_AT_TAG_RE.match((tag or "").strip())
    if not m:
        return ""
    return (m.group(1) or m.group(2) or m.group(3) or "").strip()


def extract_feishu_at_tags(raw_text: str) -> list[str]:
    """按原始出现顺序提取原稿中所有飞书原生 ``<at>`` 提及标签。"""
    if not raw_text:
        return []
    return [m.group(0) for m in FEISHU_AT_TAG_RE.finditer(raw_text)]


def strip_and_preserve_protocol_blocks(raw_text: str) -> StrippedProtocolPayload:
    """送转译模型前，先确定性剥离并保全决策卡围栏与 ``frago_ui_component`` 块。"""
    text = (raw_text or "").strip()
    artifact_refs = tuple(extract_artifact_refs(text))
    at_tags = tuple(extract_feishu_at_tags(text))

    clean_text, parsed_card = split_text_and_decision_card(text)
    ui_blocks: list[str] = []

    def _capture_ui_block(match: re.Match[str]) -> str:
        ui_blocks.append(match.group(0))
        return ""

    pure_prose = _UI_COMPONENT_FENCE_RE.sub(_capture_ui_block, clean_text).strip()
    return StrippedProtocolPayload(
        pure_prose=pure_prose,
        decision_card=parsed_card if isinstance(parsed_card, dict) else None,
        ui_component_blocks=tuple(ui_blocks),
        artifact_refs=artifact_refs,
        feishu_at_tags=at_tags,
    )


def has_technical_noise(text: str) -> bool:
    """判定短文本是否包含技术噪声例外（代码块、报错堆栈、裸 JSON 或 ≥2 处绝对路径）。"""
    s = text or ""
    if _CODE_FENCE_RE.search(s):
        return True
    if _STACK_TRACE_RE.search(s):
        return True
    if _BARE_JSON_OBJ_RE.search(s):
        return True
    if len(_ABS_PATH_RE.findall(s)) >= 2:
        return True
    return False


def evaluate_policy_skip(
    pure_prose: str,
    *,
    audience: str,
    origin: str,
    policy: Mapping[str, Any] | None = None,
) -> tuple[bool, str | None]:
    """按 ``HumanOutputPolicy`` 判定本轮是否应跳过转译，返回 ``(should_skip, reason_code)``。"""
    pol = policy if policy is not None else load_human_output_policy()
    if not bool(pol.get("enabled", True)):
        return True, HumanOutputReasonCode.AUDIENCE_EXCLUDED.value

    excluded_origins = {str(x).strip().lower() for x in (pol.get("excluded_origins") or ())}
    if str(origin or "").strip().lower() in excluded_origins:
        return True, HumanOutputReasonCode.ORIGIN_EXCLUDED.value

    eligible_audiences = {str(x).strip().lower() for x in (pol.get("eligible_audiences") or ())}
    if str(audience or "").strip().lower() not in eligible_audiences:
        return True, HumanOutputReasonCode.AUDIENCE_EXCLUDED.value

    stripped = (pure_prose or "").strip()
    if not stripped:
        return True, HumanOutputReasonCode.SHORT_REPLY.value

    # 计算去 <at> 标签后的纯内容字数，避免提及标签虚增短确认字数
    prose_without_at = FEISHU_AT_TAG_RE.sub("", stripped).strip()
    threshold = int(pol.get("min_raw_chars_threshold", HUMAN_OUTPUT_MIN_RAW_CHARS))
    if len(prose_without_at) <= threshold and not has_technical_noise(stripped):
        return True, HumanOutputReasonCode.SHORT_REPLY.value

    return False, None


def enforce_output_guardrails(
    raw_text: str,
    candidate_text: str,
) -> tuple[bool, str, str | None]:
    """后验确定性护栏：全量 ``<at>`` 集合保真、去私密路径、防密钥泄漏。

    Returns:
        ``(ok, guarded_text, reject_reason_code)``
    """
    text = (candidate_text or "").strip()
    # 剥离模型偶发外包 markdown 围栏
    if text.startswith("```") and text.endswith("```") and "\n" in text:
        inner = text.split("\n", 1)[1]
        if inner.endswith("```"):
            text = inner[:-3].strip()
    if not text:
        return False, "", HumanOutputReasonCode.GUARD_REJECTED.value

    # 脱敏 + 拦截任何残余密钥
    text = redact_secrets(text)
    if _SECRET_LEAK_RE.search(text):
        return False, "", HumanOutputReasonCode.GUARD_REJECTED.value

    # 通道中立：清洗模型误带的 file:// 或本机 /Users / /home 绝对路径
    text = re.sub(
        r"\[([^\]]+)\]\(\s*<?file://[^>\s)]+>?\s*\)",
        r"\1",
        text,
        flags=re.IGNORECASE,
    )
    text = _PRIVATE_LOCAL_PATH_RE.sub("（相关文件）", text)

    # 全量 <at> 标签集合保真（保留原稿中全部被提及 open_id）
    orig_tags = extract_feishu_at_tags(raw_text)
    if orig_tags:
        present_ids: set[str] = set()
        for m in FEISHU_AT_TAG_RE.finditer(text):
            aid = _extract_feishu_at_id(m.group(0))
            if aid:
                present_ids.add(aid)
        missing_tags: list[str] = []
        seen_missing_ids: set[str] = set()
        for tag in orig_tags:
            aid = _extract_feishu_at_id(tag)
            if not aid:
                continue
            if aid not in present_ids and aid not in seen_missing_ids:
                missing_tags.append(tag)
                seen_missing_ids.add(aid)
        if missing_tags:
            text = f"{' '.join(missing_tags)} {text}".strip()

        # 二次复核：确保原稿全部 open_id 已出现在最终正文
        final_ids = {
            aid
            for m in FEISHU_AT_TAG_RE.finditer(text)
            if (aid := _extract_feishu_at_id(m.group(0)))
        }
        orig_ids = {
            aid
            for tag in orig_tags
            if (aid := _extract_feishu_at_id(tag))
        }
        if not orig_ids.issubset(final_ids):
            return False, "", HumanOutputReasonCode.GUARD_REJECTED.value

    if _PRIVATE_LOCAL_PATH_RE.search(text) or _SECRET_LEAK_RE.search(text):
        return False, "", HumanOutputReasonCode.GUARD_REJECTED.value

    return True, text, None


# ── 旁挂存储读写与单调水标 ──────────────────────────────────────────────────


def to_public_projection(record: Mapping[str, Any]) -> dict[str, Any]:
    """裁剪为 Phase 1 冻结契约规定的 9 字段只读投影。"""
    status = str(record.get("status") or TurnHumanOutputState.FALLBACK_RAW.value)
    if status not in HUMAN_OUTPUT_STATUSES:
        status = TurnHumanOutputState.FALLBACK_RAW.value
    rc = record.get("reason_code")
    if rc is not None and str(rc) not in HUMAN_OUTPUT_REASON_CODES:
        rc = HumanOutputReasonCode.MODEL_ERROR.value
    covered = record.get("covered_record_ids")
    covered_list = [str(x) for x in covered if str(x)] if isinstance(covered, list) else []
    refs = record.get("artifact_refs")
    refs_list = [dict(x) for x in refs if isinstance(x, Mapping)] if isinstance(refs, list) else []
    gen_at = record.get("generated_at")
    gen_ms = int(gen_at) if isinstance(gen_at, (int, float)) else int(time.time() * 1000)
    return {
        "status": status,
        "text": record.get("text") if isinstance(record.get("text"), str) else None,
        "reason_code": str(rc) if rc is not None else None,
        "turn_marker": str(record.get("turn_marker") or ""),
        "record_id": str(record["record_id"]) if record.get("record_id") else None,
        "covered_record_ids": covered_list,
        "artifact_refs": refs_list,
        "model_role": str(record.get("model_role") or HUMAN_OUTPUT_MODEL_ROLE),
        "generated_at": gen_ms,
    }


def read_human_output_entries(
    session_id: str,
    family: str,
    *,
    base_dir: Path | None = None,
) -> tuple[int, list[dict[str, Any]]]:
    """读取会话旁挂 ``human-outputs.jsonl``，返回 ``(latest_rev, entries_in_order)``。"""
    path = human_output_file(session_id, family, base_dir=base_dir)
    if not path.is_file():
        return 0, []
    latest_rev = 0
    entries: list[dict[str, Any]] = []
    try:
        with path.open("r", encoding="utf-8") as fh:
            for raw_line in fh:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(obj, dict):
                    continue
                rev = int(obj.get("human_output_rev") or 0)
                if rev > latest_rev:
                    latest_rev = rev
                entries.append(obj)
    except OSError:
        return 0, []
    return latest_rev, entries


def read_human_output_snapshot(
    session_id: str,
    family: str,
    *,
    base_dir: Path | None = None,
) -> tuple[int, dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    """返回 ``(latest_rev, by_turn_marker, by_record_id)``（按最后一次写入胜出）。"""
    latest_rev, entries = read_human_output_entries(session_id, family, base_dir=base_dir)
    by_marker: dict[str, dict[str, Any]] = {}
    by_record_id: dict[str, dict[str, Any]] = {}
    for obj in entries:
        marker = str(obj.get("turn_marker") or "").strip()
        if marker:
            by_marker[marker] = obj
        rid = str(obj.get("record_id") or "").strip()
        if rid:
            by_record_id[rid] = obj
    return latest_rev, by_marker, by_record_id


def get_human_output_rev(
    session_id: str,
    family: str,
    *,
    base_dir: Path | None = None,
) -> int:
    """只读返回当前会话旁挂 ``human_output_rev`` 单调水标（无文件返回 0）。"""
    rev, _ = read_human_output_entries(session_id, family, base_dir=base_dir)
    return rev


def read_human_outputs_delta(
    session_id: str,
    family: str,
    *,
    after_rev: int = 0,
    base_dir: Path | None = None,
) -> tuple[int, list[dict[str, Any]]]:
    """返回 ``human_output_rev > after_rev`` 的最新去重投影列表（供 ``POST /reconcile`` 下发）。"""
    latest_rev, entries = read_human_output_entries(session_id, family, base_dir=base_dir)
    if latest_rev <= after_rev:
        return latest_rev, []
    # 同一 turn_marker 仅保留最新一条
    latest_by_key: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for obj in entries:
        rev = int(obj.get("human_output_rev") or 0)
        if rev <= after_rev:
            continue
        key = str(obj.get("turn_marker") or obj.get("record_id") or f"rev:{rev}")
        if key in latest_by_key:
            order.remove(key)
        latest_by_key[key] = obj
        order.append(key)
    delta = [
        {
            **to_public_projection(latest_by_key[k]),
            "human_output_rev": int(latest_by_key[k].get("human_output_rev") or 0),
        }
        for k in order
    ]
    return latest_rev, delta


def append_human_output_entry(
    session_id: str,
    family: str,
    entry: Mapping[str, Any],
    *,
    base_dir: Path | None = None,
) -> dict[str, Any]:
    """原子追加一条人话投影记录并递增 ``human_output_rev``。"""
    lock = _store_lock_for(session_id)
    with lock:
        path = human_output_file(session_id, family, base_dir=base_dir)
        path.parent.mkdir(parents=True, exist_ok=True)
        cur_rev, _ = read_human_output_entries(session_id, family, base_dir=base_dir)
        next_rev = cur_rev + 1
        row = dict(entry)
        row["session_id"] = session_id
        row["family"] = normalize_family_dir(family)
        row["human_output_rev"] = next_rev
        if not isinstance(row.get("generated_at"), (int, float)):
            row["generated_at"] = int(time.time() * 1000)
        line = json.dumps(row, ensure_ascii=False) + "\n"
        with path.open("a", encoding="utf-8") as fh:
            fh.write(line)
            fh.flush()
        return row


# ── 上下文三明治提取与轮次锚点解析 ──────────────────────────────────────────


def load_observer_progress_context(
    session_id: str,
    family: str,
    *,
    base_dir: Path | None = None,
) -> dict[str, Any]:
    """只读 ``observer-slots.json``（按结构读取 ``tail``，绝不当字符串读）。"""
    path = human_output_session_dir(session_id, family, base_dir=base_dir) / "observer-slots.json"
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}

    ctx: dict[str, Any] = {}
    phase_goal = str(data.get("phase_goal") or "").strip()
    if phase_goal:
        ctx["phase_goal"] = phase_goal

    anchor = data.get("anchor")
    if isinstance(anchor, dict):
        a_text = str(anchor.get("text") or "").strip()
        if a_text:
            ctx["anchor"] = a_text[:300]

    decision = str(data.get("decision") or "").strip()
    if decision:
        ctx["decision"] = decision[:400]

    raw_tail = data.get("tail")
    if isinstance(raw_tail, dict):
        t_text = str(raw_tail.get("text") or "").strip()
        if t_text:
            ctx["tail"] = {
                "kind": str(raw_tail.get("kind") or "output"),
                "text": t_text[:400],
            }

    raw_tasks = data.get("tasks")
    if isinstance(raw_tasks, list) and raw_tasks:
        tasks_brief: list[dict[str, str]] = []
        for t in raw_tasks[-8:]:
            if not isinstance(t, dict):
                continue
            title = str(t.get("title") or "").strip()
            if not title:
                continue
            tasks_brief.append(
                {
                    "title": title[:120],
                    "status": str(t.get("status") or ""),
                    "conclusion": str(t.get("conclusion") or "")[:160],
                }
            )
        if tasks_brief:
            ctx["tasks"] = tasks_brief

    return ctx


def _extract_record_display_text(rec: Any) -> str:
    payload = getattr(rec, "payload", None)
    if not isinstance(payload, Mapping):
        return ""
    for key in ("text", "content", "summary", "command", "name"):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def extract_recent_turns_summary(
    session_id: str,
    *,
    max_turns: int = HUMAN_OUTPUT_DEFAULT_MAX_TURNS,
    max_chars: int = HUMAN_OUTPUT_MAX_CONTEXT_CHARS,
    records: Sequence[Any] | None = None,
) -> list[dict[str, Any]]:
    """按「轮次（由主会话 ``user.say`` 分界）」截取最近 N 轮核心动作摘要（已清洗脱敏）。"""
    if records is None:
        try:
            from frago.session import record_reader

            records = record_reader.read_records(session_id, tail=True, limit=300)
        except Exception:  # noqa: BLE001
            return []

    main_recs = [r for r in records if not getattr(r, "agent_path", None)]
    if not main_recs:
        return []

    turns: list[list[Any]] = []
    cur: list[Any] = []
    for rec in main_recs:
        kind = str(getattr(rec, "kind", "") or "")
        if kind == "user.say" and cur:
            turns.append(cur)
            cur = [rec]
        else:
            cur.append(rec)
    if cur:
        turns.append(cur)

    selected = turns[-max(1, int(max_turns)) :]
    summaries: list[dict[str, Any]] = []
    budget = max(1000, int(max_chars))
    used = 0

    for idx, turn_recs in enumerate(selected, 1):
        user_msg = ""
        tool_names: list[str] = []
        agent_parts: list[str] = []
        for rec in turn_recs:
            kind = str(getattr(rec, "kind", "") or "")
            payload = getattr(rec, "payload", None) or {}
            if kind == "user.say":
                raw = clean_record_text(_extract_record_display_text(rec))
                if raw:
                    user_msg = (user_msg + "\n" + raw).strip() if user_msg else raw
            elif kind == "tool.call":
                name = str(payload.get("name") or payload.get("tool") or "").strip()
                if name:
                    tool_names.append(name)
            elif kind == "agent.say":
                raw = clean_record_text(_extract_record_display_text(rec))
                if raw:
                    agent_parts.append(raw)

        item = {
            "turn": idx,
            "user": redact_secrets(user_msg)[:600],
            "tools": tool_names[-12:],
            "assistant": redact_secrets("\n".join(agent_parts))[:1_200],
        }
        est = len(item["user"]) + len(item["assistant"]) + len(item["tools"]) * 16 + 64
        if used + est > budget and summaries:
            break
        used += est
        summaries.append(item)

    return summaries


def resolve_turn_anchor_records(
    session_id: str,
    *,
    records: Sequence[Any] | None = None,
) -> tuple[str | None, list[str]]:
    """定位最新一轮主会话 ``stop`` 终答锚点 ``record_id`` 与多气泡覆盖集合 ``covered_record_ids``。

    与前端 ``computeFinalAgentSayIds`` 对齐：从尾部找到最后一个主会话轮次里、
    最后一个 ``tool.call`` 之后的全部连续终答 ``agent.say`` ID；取末条作为主锚点 ``record_id``。
    """
    if records is None:
        try:
            from frago.session import record_reader

            records = record_reader.read_records(session_id, tail=True, limit=120)
        except Exception:  # noqa: BLE001
            return None, []

    main_recs = [r for r in records if not getattr(r, "agent_path", None)]
    if not main_recs:
        return None, []

    # 从尾部逆向收集同一终答段（遇 user.say / tool.call / tool.result 截断）
    trailing_say_ids: list[str] = []
    for rec in reversed(main_recs):
        kind = str(getattr(rec, "kind", "") or "")
        if kind == "agent.say":
            rid = str(getattr(rec, "id", "") or "").strip()
            if rid:
                trailing_say_ids.append(rid)
        elif kind in ("user.say", "tool.call", "tool.result", "interrupt"):
            if trailing_say_ids:
                break
            if kind == "user.say":
                break
        # agent.think / usage.tick / session.state / media.attach 等跳过继续扫

    if not trailing_say_ids:
        return None, []
    trailing_say_ids.reverse()
    return trailing_say_ids[-1], trailing_say_ids


def build_humanize_prompt(
    *,
    progress_ctx: Mapping[str, Any],
    recent_turns: Sequence[Mapping[str, Any]],
    pure_prose: str,
) -> str:
    """组装三段减法输入给 ``frago-core ask --role observer``。"""
    parts: list[str] = []
    parts.append("## 一、当前阶段进度与目标")
    if progress_ctx:
        parts.append(json.dumps(progress_ctx, ensure_ascii=False, indent=2))
    else:
        parts.append("（无旁路进度槽位）")

    parts.append("\n## 二、最近几轮核心执行摘要")
    if recent_turns:
        parts.append(json.dumps(list(recent_turns), ensure_ascii=False, indent=2))
    else:
        parts.append("（无历史轮次摘要）")

    parts.append("\n## 三、本轮收尾原稿（请按规矩转译为人话正文）")
    parts.append(redact_secrets(pure_prose)[:10_000])
    return "\n".join(parts)


# ── frago-core ask --role observer 单轮无状态调用 ───────────────────────────


def ensure_human_output_instructions() -> Path:
    """幂等确保 ``~/.frago/hook/human_output.md`` 存在（绝不覆盖用户已改文件）。"""
    hook_dir = Path.home() / ".frago" / "hook"
    target = hook_dir / HUMAN_OUTPUT_INSTRUCTIONS_FILE
    if target.is_file():
        return target
    src = Path(__file__).resolve().parent.parent / "resources" / "hook" / HUMAN_OUTPUT_INSTRUCTIONS_FILE
    if src.is_file():
        hook_dir.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(f".{HUMAN_OUTPUT_INSTRUCTIONS_FILE}.tmp{os.getpid()}")
        try:
            tmp.write_text(src.read_text(encoding="utf-8"), encoding="utf-8")
            os.replace(tmp, target)
        except OSError:
            with contextlib.suppress(OSError):
                tmp.unlink()
    return target


def supports_frago_core_ask(binary: str) -> bool:
    """按 ``(mtime, size)`` 缓存探测 ``frago-core`` 是否支持 ``ask`` 子命令。"""
    try:
        st = os.stat(binary)
    except OSError:
        return False
    with _ASK_SUPPORT_LOCK:
        cached = _ASK_SUPPORT_CACHE.get(binary)
        if cached and cached[0] == st.st_mtime and cached[1] == st.st_size:
            return cached[2]
    try:
        res = subprocess.run(
            [binary, "--help"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=10,
            check=False,
        )
        out = (res.stdout or "") + (res.stderr or "")
        ok = "frago-core ask" in out
    except (OSError, subprocess.SubprocessError):
        ok = False
    with _ASK_SUPPORT_LOCK:
        _ASK_SUPPORT_CACHE[binary] = (st.st_mtime, st.st_size, ok)
    return ok


def default_ask_human_output(
    prompt: str,
    *,
    role: str = HUMAN_OUTPUT_MODEL_ROLE,
    timeout_s: float = HUMAN_OUTPUT_BACKGROUND_TIMEOUT_S,
    max_tokens: int = HUMAN_OUTPUT_MAX_TOKENS,
) -> dict[str, Any]:
    """调用 ``frago-core ask --role observer --instructions human_output.md`` 单轮转译。"""
    from frago.init.hook_binary import get_hook_binary_path

    binary = get_hook_binary_path()
    if not supports_frago_core_ask(binary):
        return {
            "ok": False,
            "reason_code": HumanOutputReasonCode.ASK_UNSUPPORTED.value,
            "error": "installed frago-core does not support ask subcommand",
        }
    ensure_human_output_instructions()
    timeout_ms = max(1_000, int(timeout_s * 1000))
    argv = [
        binary,
        "ask",
        "--role",
        role,
        "--instructions",
        HUMAN_OUTPUT_INSTRUCTIONS_FILE,
        "--timeout-ms",
        str(timeout_ms),
        "--max-tokens",
        str(max_tokens),
    ]
    try:
        proc = subprocess.Popen(
            argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
        )
    except OSError as exc:
        return {
            "ok": False,
            "reason_code": HumanOutputReasonCode.MODEL_ERROR.value,
            "error": f"failed to launch frago-core: {exc}",
        }
    try:
        out, _err = proc.communicate(prompt, timeout=timeout_s + 5.0)
    except subprocess.TimeoutExpired:
        proc.kill()
        with contextlib.suppress(Exception):
            proc.communicate()
        return {
            "ok": False,
            "reason_code": HumanOutputReasonCode.TIMEOUT.value,
            "error": "frago-core ask timed out",
        }

    lines = [ln.strip() for ln in (out or "").splitlines() if ln.strip()]
    if not lines:
        return {
            "ok": False,
            "reason_code": HumanOutputReasonCode.MODEL_ERROR.value,
            "error": "frago-core ask returned empty output",
        }
    try:
        reply = json.loads(lines[-1])
    except ValueError:
        return {
            "ok": False,
            "reason_code": HumanOutputReasonCode.MODEL_ERROR.value,
            "error": "frago-core ask returned invalid JSON",
        }
    if not isinstance(reply, dict):
        return {
            "ok": False,
            "reason_code": HumanOutputReasonCode.MODEL_ERROR.value,
            "error": "frago-core ask returned non-dict JSON",
        }
    if not reply.get("ok"):
        kind = str(reply.get("kind") or "").lower()
        rc = (
            HumanOutputReasonCode.TIMEOUT.value
            if "timeout" in kind
            else HumanOutputReasonCode.MODEL_ERROR.value
        )
        return {
            "ok": False,
            "reason_code": rc,
            "error": str(reply.get("error") or "frago-core ask failed"),
        }
    return {
        "ok": True,
        "text": str(reply.get("text") or ""),
        "model": reply.get("model"),
    }


def is_observer_role_bound() -> bool:
    """复用旁路观察器角色绑定检查，未绑静默跳过。"""
    try:
        from frago.server.services.session_observer import observer_bound

        return bool(observer_bound())
    except Exception:  # noqa: BLE001
        return False


# ── 本体动作契约守护的核心合成入口 ──────────────────────────────────────────


@ontological_action(_SYNTHESIZE_HUMAN_OUTPUT_CONTRACT)
def synthesize_human_output(
    *,
    session_id: str,
    family: str,
    turn_marker: str,
    raw_text: str,
    audience: str = "human_direct",
    origin: str = "channel",
    mutate_transcript_requested: bool = False,
    record_id: str | None = None,
    covered_record_ids: Sequence[str] | None = None,
    max_turns: int | None = None,
    timeout_s: float | None = None,
    save: bool = True,
    force: bool = False,
    base_dir: Path | None = None,
    records: Sequence[Any] | None = None,
    ask_fn: Callable[[str], dict[str, Any]] | None = None,
    bound_fn: Callable[[], bool] | None = None,
    policy: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """受 ``synthesize_human_output`` 本体动作契约守护的单轮人话合成入口（三级降级链）。"""
    del mutate_transcript_requested  # 契约前置与不变量强制其为 False

    started = time.monotonic()
    pol = dict(policy) if policy is not None else load_human_output_policy()
    model_role = str(pol.get("model_role") or HUMAN_OUTPUT_MODEL_ROLE)
    turns_win = int(max_turns if max_turns is not None else pol.get("recent_turns_window", HUMAN_OUTPUT_DEFAULT_MAX_TURNS))
    effective_timeout = float(
        timeout_s if timeout_s is not None else pol.get("background_timeout_seconds", HUMAN_OUTPUT_BACKGROUND_TIMEOUT_S)
    )

    stripped = strip_and_preserve_protocol_blocks(raw_text)
    raw_sha = compute_raw_sha256(raw_text)

    # 解析锚定键（若调用方未显式传，则从统一记录流尾部解析）
    eff_record_id = record_id
    eff_covered = list(covered_record_ids) if covered_record_ids is not None else []
    if eff_record_id is None and not eff_covered:
        eff_record_id, eff_covered = resolve_turn_anchor_records(session_id, records=records)
    elif eff_record_id is not None and not eff_covered:
        eff_covered = [eff_record_id]

    def _finish(
        *,
        status: str,
        text: str | None,
        reason_code: str | None,
        persist: bool = save,
        model_name: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "status": status,
            "text": text,
            "reason_code": reason_code,
            "turn_marker": turn_marker,
            "record_id": eff_record_id,
            "covered_record_ids": eff_covered,
            "artifact_refs": list(stripped.artifact_refs),
            "model_role": model_role,
            "generated_at": int(time.time() * 1000),
            "raw_sha256": raw_sha,
            "latency_ms": int((time.monotonic() - started) * 1000),
            "decision_card": stripped.decision_card,
        }
        if model_name:
            payload["model"] = model_name
        if persist:
            saved = append_human_output_entry(session_id, family, payload, base_dir=base_dir)
            payload["human_output_rev"] = int(saved.get("human_output_rev") or 0)
        else:
            payload["human_output_rev"] = get_human_output_rev(session_id, family, base_dir=base_dir)
        return payload

    # L1：同 (session_id, turn_marker, raw_sha256) 缓存命中直返
    if not force:
        latest_rev, by_marker, _ = read_human_output_snapshot(session_id, family, base_dir=base_dir)
        cached = by_marker.get(turn_marker)
        if (
            cached is not None
            and cached.get("raw_sha256") == raw_sha
            and cached.get("status") in (TurnHumanOutputState.READY.value, TurnHumanOutputState.SKIPPED.value)
        ):
            out = dict(cached)
            out["cached"] = True
            out["decision_card"] = stripped.decision_card
            out["human_output_rev"] = int(cached.get("human_output_rev") or latest_rev)
            return out

    # 策略跳过检查（非受众 / 排除发起源 / ≤140 字无技术噪声短回复）
    should_skip, skip_reason = evaluate_policy_skip(
        stripped.pure_prose,
        audience=audience,
        origin=origin,
        policy=pol,
    )
    if should_skip:
        return _finish(
            status=TurnHumanOutputState.SKIPPED.value,
            text=None,
            reason_code=skip_reason or HumanOutputReasonCode.SHORT_REPLY.value,
        )

    # L3 前置：未绑 observer 角色时静默降级
    check_bound = bound_fn if bound_fn is not None else is_observer_role_bound
    if ask_fn is None and not check_bound():
        return _finish(
            status=TurnHumanOutputState.FALLBACK_RAW.value,
            text=None,
            reason_code=HumanOutputReasonCode.OBSERVER_UNCONFIGURED.value,
        )

    # L2：拼装三段减法输入并单轮调用 frago-core ask
    progress_ctx = load_observer_progress_context(session_id, family, base_dir=base_dir)
    recent_turns = extract_recent_turns_summary(
        session_id,
        max_turns=turns_win,
        max_chars=HUMAN_OUTPUT_MAX_CONTEXT_CHARS,
        records=records,
    )
    prompt = build_humanize_prompt(
        progress_ctx=progress_ctx,
        recent_turns=recent_turns,
        pure_prose=stripped.pure_prose,
    )

    if ask_fn is not None:
        reply = ask_fn(prompt)
    else:
        reply = default_ask_human_output(
            prompt,
            role=model_role,
            timeout_s=effective_timeout,
        )

    if not isinstance(reply, Mapping) or not reply.get("ok"):
        rc = str((reply or {}).get("reason_code") or HumanOutputReasonCode.MODEL_ERROR.value)
        if rc not in HUMAN_OUTPUT_REASON_CODES:
            rc = HumanOutputReasonCode.MODEL_ERROR.value
        return _finish(
            status=TurnHumanOutputState.FALLBACK_RAW.value,
            text=None,
            reason_code=rc,
        )

    candidate = str(reply.get("text") or "")
    ok, guarded, reject_rc = enforce_output_guardrails(raw_text, candidate)
    if not ok:
        return _finish(
            status=TurnHumanOutputState.FALLBACK_RAW.value,
            text=None,
            reason_code=reject_rc or HumanOutputReasonCode.GUARD_REJECTED.value,
        )

    return _finish(
        status=TurnHumanOutputState.READY.value,
        text=guarded,
        reason_code=None,
        model_name=str(reply.get("model") or "") or None,
    )
