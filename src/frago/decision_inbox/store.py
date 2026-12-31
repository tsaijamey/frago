"""统一决策收件箱受管持久化底座（SQLite WAL + append-only events.jsonl）。

默认落盘在 ``~/.frago/decision-inbox/``（支持 ``FRAGO_DECISION_INBOX_DIR`` 环境变量覆盖以便
测试隔离）。遵循零先验配置原则：在空目录或全新环境执行只读查询时直接返回空集合，不报错也不
预先污染磁盘；仅在首次写入提案或状态跃迁时按需建目录建表。
"""

from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, NamedTuple

ENV_INBOX_DIR = "FRAGO_DECISION_INBOX_DIR"


def resolve_decision_inbox_dir(root_dir: Path | None = None) -> Path:
    if root_dir is not None:
        return Path(root_dir)
    override = os.environ.get(ENV_INBOX_DIR, "").strip()
    if override:
        return Path(override)
    return Path.home() / ".frago" / "decision-inbox"


_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS proposals (
    proposal_id TEXT PRIMARY KEY,
    dedup_key TEXT NOT NULL,
    source TEXT NOT NULL,
    source_label TEXT NOT NULL,
    action_type TEXT NOT NULL,
    risk TEXT NOT NULL,
    risk_label TEXT NOT NULL,
    irreversible INTEGER NOT NULL DEFAULT 0,
    title TEXT NOT NULL,
    summary TEXT NOT NULL DEFAULT '',
    why TEXT NOT NULL DEFAULT '',
    skip_reason TEXT NOT NULL DEFAULT '',
    impact_scope TEXT NOT NULL DEFAULT '',
    evidence TEXT NOT NULL DEFAULT '',
    options_json TEXT NOT NULL DEFAULT '[]',
    recommended TEXT,
    selected_opt TEXT,
    draft TEXT,
    suggestion TEXT,
    session_id TEXT,
    schedule_id TEXT,
    schedule_name TEXT,
    employee_id TEXT,
    employee_name TEXT,
    employee_color TEXT,
    status TEXT NOT NULL,
    ttl_hours REAL NOT NULL DEFAULT 72.0,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    last_seen_at REAL NOT NULL,
    expires_at REAL NOT NULL,
    occurrence_count INTEGER NOT NULL DEFAULT 1,
    last_reversible_from_state TEXT,
    resolution_json TEXT,
    schedule_notified_at REAL,
    conv_key TEXT,
    channel TEXT,
    external_message_id TEXT,
    reply_context_json TEXT,
    idempotency_key TEXT,
    auto_select_option TEXT,
    auto_select_seconds INTEGER,
    auto_select_at REAL,
    auto_select_state TEXT NOT NULL DEFAULT 'none',
    auto_select_last_patched_at REAL,
    auto_select_meta_json TEXT
);

CREATE INDEX IF NOT EXISTS idx_proposals_status ON proposals(status);
CREATE INDEX IF NOT EXISTS idx_proposals_dedup ON proposals(dedup_key, status);
CREATE INDEX IF NOT EXISTS idx_proposals_schedule ON proposals(schedule_id, status);
CREATE INDEX IF NOT EXISTS idx_proposals_session ON proposals(session_id, status);
"""

_MIGRATION_COLUMNS: tuple[tuple[str, str], ...] = (
    ("conv_key", "TEXT"),
    ("channel", "TEXT"),
    ("external_message_id", "TEXT"),
    ("reply_context_json", "TEXT"),
    ("idempotency_key", "TEXT"),
    ("auto_select_option", "TEXT"),
    ("auto_select_seconds", "INTEGER"),
    ("auto_select_at", "REAL"),
    ("auto_select_state", "TEXT NOT NULL DEFAULT 'none'"),
    ("auto_select_last_patched_at", "REAL"),
    ("auto_select_meta_json", "TEXT"),
)

_POST_MIGRATION_INDEX_SQL = """
CREATE INDEX IF NOT EXISTS idx_proposals_conv ON proposals(conv_key, status);
CREATE INDEX IF NOT EXISTS idx_proposals_idem ON proposals(idempotency_key);
CREATE INDEX IF NOT EXISTS idx_proposals_auto_select ON proposals(status, auto_select_state, auto_select_at);
"""


def _ensure_schema(conn: sqlite3.Connection) -> None:
    """使用 ``PRAGMA table_info`` 幂等补齐新增渠道/倒计时列与索引，平滑升级旧库。"""
    rows = conn.execute("PRAGMA table_info(proposals)").fetchall()
    if not rows:
        return
    existing_cols = {str(r[1]) for r in rows}
    changed = False
    for col_name, col_type in _MIGRATION_COLUMNS:
        if col_name not in existing_cols:
            conn.execute(f"ALTER TABLE proposals ADD COLUMN {col_name} {col_type}")
            changed = True
    # 检查新增索引是否已存在，避免无谓写盘
    existing_indexes = {
        str(r[1]) for r in conn.execute("PRAGMA index_list(proposals)").fetchall()
    }
    if (
        changed
        or "idx_proposals_conv" not in existing_indexes
        or "idx_proposals_idem" not in existing_indexes
        or "idx_proposals_auto_select" not in existing_indexes
    ):
        conn.executescript(_POST_MIGRATION_INDEX_SQL)
        conn.commit()


def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    options_raw = row["options_json"] or "[]"
    try:
        options = json.loads(options_raw)
        if not isinstance(options, list):
            options = []
    except json.JSONDecodeError:
        options = []

    res_raw = row["resolution_json"]
    resolution: dict[str, Any] | None = None
    if res_raw:
        try:
            parsed = json.loads(res_raw)
            if isinstance(parsed, dict):
                resolution = parsed
        except json.JSONDecodeError:
            resolution = None

    row_keys = set(row.keys())
    reply_context: dict[str, Any] | None = None
    rc_raw = row["reply_context_json"] if "reply_context_json" in row_keys else None
    if rc_raw:
        try:
            parsed_rc = json.loads(rc_raw)
            if isinstance(parsed_rc, dict):
                reply_context = parsed_rc
        except json.JSONDecodeError:
            reply_context = None

    auto_meta: dict[str, Any] | None = None
    am_raw = row["auto_select_meta_json"] if "auto_select_meta_json" in row_keys else None
    if am_raw:
        try:
            parsed_am = json.loads(am_raw)
            if isinstance(parsed_am, dict):
                auto_meta = parsed_am
        except json.JSONDecodeError:
            auto_meta = None

    return {
        "proposal_id": str(row["proposal_id"]),
        "dedup_key": str(row["dedup_key"]),
        "source": str(row["source"]),
        "source_label": str(row["source_label"]),
        "action_type": str(row["action_type"]),
        "risk": str(row["risk"]),
        "risk_label": str(row["risk_label"]),
        "irreversible": bool(row["irreversible"]),
        "title": str(row["title"]),
        "summary": str(row["summary"] or ""),
        "why": str(row["why"] or ""),
        "skip_reason": str(row["skip_reason"] or ""),
        "impact_scope": str(row["impact_scope"] or ""),
        "evidence": str(row["evidence"] or ""),
        "options": options,
        "recommended": row["recommended"],
        "selected_opt": row["selected_opt"],
        "draft": row["draft"],
        "suggestion": row["suggestion"],
        "session_id": row["session_id"],
        "schedule_id": row["schedule_id"],
        "schedule_name": row["schedule_name"],
        "employee_id": row["employee_id"],
        "employee_name": row["employee_name"],
        "employee_color": row["employee_color"],
        "conv_key": row["conv_key"] if "conv_key" in row_keys else None,
        "channel": row["channel"] if "channel" in row_keys else None,
        "external_message_id": (
            row["external_message_id"] if "external_message_id" in row_keys else None
        ),
        "reply_context": reply_context,
        "idempotency_key": (
            row["idempotency_key"] if "idempotency_key" in row_keys else None
        ),
        "auto_select_option": (
            row["auto_select_option"] if "auto_select_option" in row_keys else None
        ),
        "auto_select_seconds": (
            int(row["auto_select_seconds"])
            if "auto_select_seconds" in row_keys and row["auto_select_seconds"] is not None
            else None
        ),
        "auto_select_at": (
            float(row["auto_select_at"])
            if "auto_select_at" in row_keys and row["auto_select_at"] is not None
            else None
        ),
        "auto_select_state": (
            str(row["auto_select_state"] or "none")
            if "auto_select_state" in row_keys
            else "none"
        ),
        "auto_select_last_patched_at": (
            float(row["auto_select_last_patched_at"])
            if "auto_select_last_patched_at" in row_keys
            and row["auto_select_last_patched_at"] is not None
            else None
        ),
        "auto_select_meta": auto_meta,
        "status": str(row["status"]),
        "ttl_hours": float(row["ttl_hours"]),
        "created_at": float(row["created_at"]),
        "updated_at": float(row["updated_at"]),
        "last_seen_at": float(row["last_seen_at"]),
        "expires_at": float(row["expires_at"]),
        "occurrence_count": int(row["occurrence_count"]),
        "last_reversible_from_state": row["last_reversible_from_state"],
        "resolution": resolution,
        "schedule_notified_at": (
            float(row["schedule_notified_at"])
            if row["schedule_notified_at"] is not None
            else None
        ),
    }


class CountersignRecordResult(NamedTuple):
    """单次会签原子记账返回结果。"""

    outcome: str  # "ok" | "already_signed" | "conflict" | "not_found" | "forbidden"
    item: dict[str, Any] | None
    already_signed: bool
    all_signed: bool
    progress: dict[str, Any] | None


def _normalize_required_operators(rc: dict[str, Any]) -> tuple[list[str], dict[str, str]]:
    """按顺序去重提取会签必需操作人列表及显示名映射。"""
    raw_ops = rc.get("allowed_operators") or rc.get("allowed_senders") or []
    raw_labels = rc.get("allowed_operator_labels") or []
    ops: list[str] = []
    label_by_op: dict[str, str] = {}
    seen: set[str] = set()
    if isinstance(raw_ops, list):
        for idx, raw_op in enumerate(raw_ops):
            op = str(raw_op or "").strip()
            if not op or op in seen:
                continue
            seen.add(op)
            ops.append(op)
            lbl = (
                str(raw_labels[idx]).strip()
                if isinstance(raw_labels, list) and idx < len(raw_labels) and str(raw_labels[idx] or "").strip()
                else ""
            )
            label_by_op[op] = lbl or op
    return ops, label_by_op


def _normalize_countersign_records(raw_records: Any) -> list[dict[str, Any]]:
    """兼容列表或 dict 映射形态的 ``countersign_records``，按 ``operator_id`` 去重保序。"""
    candidates: list[tuple[str, dict[str, Any]]] = []
    if isinstance(raw_records, list):
        for entry in raw_records:
            if isinstance(entry, dict):
                op_id = str(entry.get("operator_id") or "").strip()
                if op_id:
                    candidates.append((op_id, entry))
    elif isinstance(raw_records, dict):
        for k, entry in raw_records.items():
            if isinstance(entry, dict):
                op_id = str(entry.get("operator_id") or k or "").strip()
                if op_id:
                    candidates.append((op_id, entry))

    normalized: list[dict[str, Any]] = []
    seen: set[str] = set()
    for op_id, entry in candidates:
        if op_id in seen:
            continue
        seen.add(op_id)
        raw_keys = entry.get("selected_keys")
        keys = (
            [str(k).strip() for k in raw_keys if str(k or "").strip()]
            if isinstance(raw_keys, list)
            else []
        )
        signed_at_raw = entry.get("signed_at")
        signed_at = float(signed_at_raw) if signed_at_raw is not None else None
        normalized.append(
            {
                "operator_id": op_id,
                "operator_label": str(entry.get("operator_label") or entry.get("label") or op_id).strip()
                or op_id,
                "selected_keys": keys,
                "text": str(entry.get("text") or "").strip(),
                "signed_at": signed_at,
                "idempotency_key": str(entry.get("idempotency_key") or "").strip() or None,
            }
        )
    return normalized


def _format_countersign_choice_summary(
    options: list[dict[str, Any]],
    selected_keys: list[str],
    text: str,
) -> str:
    """格式化单个成员的选择与补充说明摘要。"""
    opt_map = {
        str(o.get("key") or "").strip(): o
        for o in (options or [])
        if isinstance(o, dict) and str(o.get("key") or "").strip()
    }
    clean_keys = [str(k).strip() for k in (selected_keys or []) if str(k or "").strip()]
    clean_text = str(text or "").strip()
    if clean_keys:
        parts: list[str] = []
        for key in clean_keys:
            opt = opt_map.get(key)
            lbl = str(opt.get("label") or "").strip() if opt else ""
            parts.append(f"{key} · {lbl}" if lbl else key)
        joined = "、".join(parts)
        if clean_text:
            return f"{joined}（补充：{clean_text}）"
        return joined
    if clean_text:
        return clean_text
    return "已确认"


def compute_countersign_progress(item: dict[str, Any]) -> dict[str, Any]:
    """根据条目中的 ``allowed_operators`` 与 ``countersign_records`` 计算会签实时进度。"""
    rc = item.get("reply_context") if isinstance(item.get("reply_context"), dict) else {}
    required_ops, label_by_op = _normalize_required_operators(rc)
    required_set = set(required_ops)
    options = [o for o in (item.get("options") or []) if isinstance(o, dict)]
    records = _normalize_countersign_records(rc.get("countersign_records"))

    confirmed_list: list[dict[str, Any]] = []
    confirmed_ids: set[str] = set()
    for rec in records:
        op_id = rec["operator_id"]
        if op_id not in required_set or op_id in confirmed_ids:
            continue
        confirmed_ids.add(op_id)
        configured_lbl = label_by_op.get(op_id, "")
        rec_lbl = str(rec.get("operator_label") or "").strip()
        if configured_lbl and configured_lbl != op_id:
            label = configured_lbl
        elif rec_lbl:
            label = rec_lbl
        else:
            label = op_id
        choice_summary = _format_countersign_choice_summary(
            options, rec["selected_keys"], rec["text"]
        )
        confirmed_list.append(
            {
                "operator_id": op_id,
                "label": label,
                "choice_summary": choice_summary,
                "selected_keys": list(rec["selected_keys"]),
                "text": rec["text"],
                "signed_at": rec["signed_at"],
            }
        )

    pending_list = [
        {"operator_id": op_id, "label": label_by_op.get(op_id, op_id)}
        for op_id in required_ops
        if op_id not in confirmed_ids
    ]

    return {
        "total": len(required_ops),
        "confirmed_count": len(confirmed_list),
        "pending_count": len(pending_list),
        "confirmed": confirmed_list,
        "pending": pending_list,
        "all_signed": len(required_ops) > 0 and len(pending_list) == 0,
    }


class DecisionInboxStore:
    """SQLite WAL + JSONL 审计日志受管存储。"""

    def __init__(self, root_dir: Path | None = None) -> None:
        self._explicit_root = Path(root_dir) if root_dir is not None else None
        self._lock = threading.RLock()

    @property
    def root_dir(self) -> Path:
        return resolve_decision_inbox_dir(self._explicit_root)

    @property
    def db_path(self) -> Path:
        return self.root_dir / "inbox.db"

    @property
    def events_path(self) -> Path:
        return self.root_dir / "events.jsonl"

    def _connect_existing(self) -> sqlite3.Connection | None:
        if not self.db_path.exists():
            return None
        conn = sqlite3.connect(str(self.db_path), timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=10000")
        conn.execute("PRAGMA journal_mode=WAL")
        _ensure_schema(conn)
        return conn

    def _connect_init(self) -> sqlite3.Connection:
        self.root_dir.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=10000")
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(_SCHEMA_SQL)
        _ensure_schema(conn)
        return conn

    def append_event(self, event: dict[str, Any]) -> None:
        with self._lock:
            self.root_dir.mkdir(parents=True, exist_ok=True)
            payload = {"ts": time.time(), **event}
            with self.events_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(payload, ensure_ascii=False) + "\n")

    def get(self, proposal_id: str) -> dict[str, Any] | None:
        with self._lock:
            conn = self._connect_existing()
            if conn is None:
                return None
            try:
                row = conn.execute(
                    "SELECT * FROM proposals WHERE proposal_id = ?",
                    (proposal_id,),
                ).fetchone()
                return _row_to_dict(row) if row is not None else None
            except sqlite3.OperationalError:
                return None
            finally:
                conn.close()

    def find_active_by_dedup_key(self, dedup_key: str) -> dict[str, Any] | None:
        with self._lock:
            conn = self._connect_existing()
            if conn is None:
                return None
            try:
                row = conn.execute(
                    """
                    SELECT * FROM proposals
                    WHERE dedup_key = ? AND status IN ('pending', 'snoozed')
                    ORDER BY created_at DESC
                    LIMIT 1
                    """,
                    (dedup_key,),
                ).fetchone()
                return _row_to_dict(row) if row is not None else None
            except sqlite3.OperationalError:
                return None
            finally:
                conn.close()

    def list_all(
        self,
        *,
        statuses: tuple[str, ...] | None = None,
        source: str | None = None,
        schedule_id: str | None = None,
        conv_key: str | None = None,
        session_id: str | None = None,
    ) -> list[dict[str, Any]]:
        with self._lock:
            conn = self._connect_existing()
            if conn is None:
                return []
            try:
                clauses: list[str] = []
                params: list[Any] = []
                if statuses:
                    placeholders = ",".join("?" for _ in statuses)
                    clauses.append(f"status IN ({placeholders})")
                    params.extend(statuses)
                if source:
                    clauses.append("source = ?")
                    params.append(source)
                if schedule_id:
                    clauses.append("schedule_id = ?")
                    params.append(schedule_id)
                if conv_key:
                    clauses.append("conv_key = ?")
                    params.append(conv_key)
                if session_id:
                    clauses.append("session_id = ?")
                    params.append(session_id)
                where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
                sql = f"SELECT * FROM proposals {where} ORDER BY updated_at DESC, created_at DESC"
                rows = conn.execute(sql, params).fetchall()
                return [_row_to_dict(r) for r in rows]
            except sqlite3.OperationalError:
                return []
            finally:
                conn.close()

    def find_by_idempotency_key(self, idempotency_key: str) -> dict[str, Any] | None:
        clean_key = str(idempotency_key or "").strip()
        if not clean_key:
            return None
        with self._lock:
            conn = self._connect_existing()
            if conn is None:
                return None
            try:
                row = conn.execute(
                    "SELECT * FROM proposals WHERE idempotency_key = ? LIMIT 1",
                    (clean_key,),
                ).fetchone()
                return _row_to_dict(row) if row is not None else None
            except sqlite3.OperationalError:
                return None
            finally:
                conn.close()

    def upsert(self, item: dict[str, Any], *, event_type: str, event_detail: dict[str, Any] | None = None) -> dict[str, Any]:
        with self._lock:
            conn = self._connect_init()
            try:
                conn.execute(
                    """
                    INSERT INTO proposals (
                        proposal_id, dedup_key, source, source_label, action_type,
                        risk, risk_label, irreversible, title, summary, why,
                        skip_reason, impact_scope, evidence, options_json,
                        recommended, selected_opt, draft, suggestion,
                        session_id, schedule_id, schedule_name,
                        employee_id, employee_name, employee_color,
                        status, ttl_hours, created_at, updated_at, last_seen_at,
                        expires_at, occurrence_count, last_reversible_from_state,
                        resolution_json, schedule_notified_at,
                        conv_key, channel, external_message_id,
                        reply_context_json, idempotency_key,
                        auto_select_option, auto_select_seconds, auto_select_at,
                        auto_select_state, auto_select_last_patched_at, auto_select_meta_json
                    ) VALUES (
                        :proposal_id, :dedup_key, :source, :source_label, :action_type,
                        :risk, :risk_label, :irreversible, :title, :summary, :why,
                        :skip_reason, :impact_scope, :evidence, :options_json,
                        :recommended, :selected_opt, :draft, :suggestion,
                        :session_id, :schedule_id, :schedule_name,
                        :employee_id, :employee_name, :employee_color,
                        :status, :ttl_hours, :created_at, :updated_at, :last_seen_at,
                        :expires_at, :occurrence_count, :last_reversible_from_state,
                        :resolution_json, :schedule_notified_at,
                        :conv_key, :channel, :external_message_id,
                        :reply_context_json, :idempotency_key,
                        :auto_select_option, :auto_select_seconds, :auto_select_at,
                        :auto_select_state, :auto_select_last_patched_at, :auto_select_meta_json
                    )
                    ON CONFLICT(proposal_id) DO UPDATE SET
                        dedup_key=excluded.dedup_key,
                        source=excluded.source,
                        source_label=excluded.source_label,
                        action_type=excluded.action_type,
                        risk=excluded.risk,
                        risk_label=excluded.risk_label,
                        irreversible=excluded.irreversible,
                        title=excluded.title,
                        summary=excluded.summary,
                        why=excluded.why,
                        skip_reason=excluded.skip_reason,
                        impact_scope=excluded.impact_scope,
                        evidence=excluded.evidence,
                        options_json=excluded.options_json,
                        recommended=excluded.recommended,
                        selected_opt=excluded.selected_opt,
                        draft=excluded.draft,
                        suggestion=excluded.suggestion,
                        session_id=excluded.session_id,
                        schedule_id=excluded.schedule_id,
                        schedule_name=excluded.schedule_name,
                        employee_id=excluded.employee_id,
                        employee_name=excluded.employee_name,
                        employee_color=excluded.employee_color,
                        status=excluded.status,
                        ttl_hours=excluded.ttl_hours,
                        updated_at=excluded.updated_at,
                        last_seen_at=excluded.last_seen_at,
                        expires_at=excluded.expires_at,
                        occurrence_count=excluded.occurrence_count,
                        last_reversible_from_state=excluded.last_reversible_from_state,
                        resolution_json=excluded.resolution_json,
                        schedule_notified_at=excluded.schedule_notified_at,
                        conv_key=excluded.conv_key,
                        channel=excluded.channel,
                        external_message_id=excluded.external_message_id,
                        reply_context_json=excluded.reply_context_json,
                        idempotency_key=excluded.idempotency_key,
                        auto_select_option=excluded.auto_select_option,
                        auto_select_seconds=excluded.auto_select_seconds,
                        auto_select_at=excluded.auto_select_at,
                        auto_select_state=excluded.auto_select_state,
                        auto_select_last_patched_at=excluded.auto_select_last_patched_at,
                        auto_select_meta_json=excluded.auto_select_meta_json
                    """,
                    {
                        "proposal_id": item["proposal_id"],
                        "dedup_key": item["dedup_key"],
                        "source": item["source"],
                        "source_label": item["source_label"],
                        "action_type": item["action_type"],
                        "risk": item["risk"],
                        "risk_label": item["risk_label"],
                        "irreversible": 1 if item.get("irreversible") else 0,
                        "title": item["title"],
                        "summary": item.get("summary") or "",
                        "why": item.get("why") or "",
                        "skip_reason": item.get("skip_reason") or "",
                        "impact_scope": item.get("impact_scope") or "",
                        "evidence": item.get("evidence") or "",
                        "options_json": json.dumps(item.get("options") or [], ensure_ascii=False),
                        "recommended": item.get("recommended"),
                        "selected_opt": item.get("selected_opt"),
                        "draft": item.get("draft"),
                        "suggestion": item.get("suggestion"),
                        "session_id": item.get("session_id"),
                        "schedule_id": item.get("schedule_id"),
                        "schedule_name": item.get("schedule_name"),
                        "employee_id": item.get("employee_id"),
                        "employee_name": item.get("employee_name"),
                        "employee_color": item.get("employee_color"),
                        "status": item["status"],
                        "ttl_hours": float(item.get("ttl_hours", 72.0)),
                        "created_at": float(item["created_at"]),
                        "updated_at": float(item["updated_at"]),
                        "last_seen_at": float(item["last_seen_at"]),
                        "expires_at": float(item["expires_at"]),
                        "occurrence_count": int(item.get("occurrence_count", 1)),
                        "last_reversible_from_state": item.get("last_reversible_from_state"),
                        "resolution_json": (
                            json.dumps(item["resolution"], ensure_ascii=False)
                            if item.get("resolution") is not None
                            else None
                        ),
                        "schedule_notified_at": item.get("schedule_notified_at"),
                        "conv_key": item.get("conv_key"),
                        "channel": item.get("channel"),
                        "external_message_id": item.get("external_message_id"),
                        "reply_context_json": (
                            json.dumps(item["reply_context"], ensure_ascii=False)
                            if isinstance(item.get("reply_context"), dict)
                            else None
                        ),
                        "idempotency_key": item.get("idempotency_key"),
                        "auto_select_option": item.get("auto_select_option"),
                        "auto_select_seconds": (
                            int(item["auto_select_seconds"])
                            if item.get("auto_select_seconds") is not None
                            else None
                        ),
                        "auto_select_at": (
                            float(item["auto_select_at"])
                            if item.get("auto_select_at") is not None
                            else None
                        ),
                        "auto_select_state": str(item.get("auto_select_state") or "none"),
                        "auto_select_last_patched_at": (
                            float(item["auto_select_last_patched_at"])
                            if item.get("auto_select_last_patched_at") is not None
                            else None
                        ),
                        "auto_select_meta_json": (
                            json.dumps(item["auto_select_meta"], ensure_ascii=False)
                            if isinstance(item.get("auto_select_meta"), dict)
                            else None
                        ),
                    },
                )
                conn.commit()
            finally:
                conn.close()

        self.append_event(
            {
                "event_type": event_type,
                "proposal_id": item["proposal_id"],
                "dedup_key": item["dedup_key"],
                "status": item["status"],
                **(event_detail or {}),
            }
        )
        saved = self.get(item["proposal_id"])
        assert saved is not None
        return saved

    def update_delivery_binding(
        self,
        proposal_id: str,
        *,
        external_message_id: str | None = None,
        channel: str | None = None,
        conv_key: str | None = None,
        reply_context: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """回写渠道消息外部 ID 与回复上下文绑定。"""
        with self._lock:
            conn = self._connect_existing()
            if conn is None:
                return None
            try:
                row = conn.execute(
                    "SELECT * FROM proposals WHERE proposal_id = ?",
                    (proposal_id,),
                ).fetchone()
                if row is None:
                    return None
                cur = _row_to_dict(row)
                new_ext = external_message_id or cur.get("external_message_id")
                new_ch = channel or cur.get("channel")
                new_ck = conv_key or cur.get("conv_key")
                existing_rc = (
                    cur.get("reply_context")
                    if isinstance(cur.get("reply_context"), dict)
                    else {}
                )
                if isinstance(reply_context, dict) and reply_context:
                    new_rc: dict[str, Any] | None = {**existing_rc, **reply_context}
                    for preserve_key in (
                        "secret_profile",
                        "allowed_operators",
                        "allowed_operator_labels",
                        "allowed_senders",
                        "require_all",
                        "countersign_records",
                        "card_meta",
                    ):
                        if (
                            existing_rc.get(preserve_key) and not new_rc.get(preserve_key)
                        ) or (
                            preserve_key in ("countersign_records", "card_meta")
                            and preserve_key in existing_rc
                            and new_rc.get(preserve_key) is None
                        ):
                            new_rc[preserve_key] = existing_rc[preserve_key]
                else:
                    new_rc = existing_rc or None
                now_ts = time.time()
                conn.execute(
                    """
                    UPDATE proposals
                    SET external_message_id = ?,
                        channel = ?,
                        conv_key = ?,
                        reply_context_json = ?,
                        updated_at = ?
                    WHERE proposal_id = ?
                    """,
                    (
                        new_ext,
                        new_ch,
                        new_ck,
                        json.dumps(new_rc, ensure_ascii=False) if isinstance(new_rc, dict) else None,
                        now_ts,
                        proposal_id,
                    ),
                )
                conn.commit()
            finally:
                conn.close()

        if external_message_id:
            self.append_event(
                {
                    "event_type": "proposal_delivery_bound",
                    "proposal_id": proposal_id,
                    "external_message_id": external_message_id,
                    "channel": channel,
                    "conv_key": conv_key,
                }
            )
        return self.get(proposal_id)

    def conditional_transition(
        self,
        proposal_id: str,
        *,
        expected_status: str,
        updated_item: dict[str, Any],
        event_type: str,
        event_detail: dict[str, Any] | None = None,
    ) -> tuple[str, dict[str, Any] | None]:
        """原子条件状态跃迁：仅当 SQLite 行仍处于 ``expected_status`` 时提交更新。

        返回 ``("ok", saved)``、``("not_found", None)`` 或 ``("conflict", current)``。
        """
        with self._lock:
            conn = self._connect_existing()
            if conn is None:
                return "not_found", None
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    "SELECT * FROM proposals WHERE proposal_id = ?",
                    (proposal_id,),
                ).fetchone()
                if row is None:
                    conn.rollback()
                    return "not_found", None
                cur = _row_to_dict(row)
                if cur["status"] != expected_status:
                    conn.rollback()
                    return "conflict", cur

                res_json = (
                    json.dumps(updated_item["resolution"], ensure_ascii=False)
                    if updated_item.get("resolution") is not None
                    else None
                )
                meta_json = (
                    json.dumps(updated_item["auto_select_meta"], ensure_ascii=False)
                    if isinstance(updated_item.get("auto_select_meta"), dict)
                    else None
                )
                cursor = conn.execute(
                    """
                    UPDATE proposals
                    SET status = ?,
                        updated_at = ?,
                        last_reversible_from_state = ?,
                        resolution_json = ?,
                        selected_opt = ?,
                        idempotency_key = ?,
                        auto_select_state = ?,
                        auto_select_meta_json = ?
                    WHERE proposal_id = ? AND status = ?
                    """,
                    (
                        updated_item["status"],
                        float(updated_item["updated_at"]),
                        updated_item.get("last_reversible_from_state"),
                        res_json,
                        updated_item.get("selected_opt"),
                        updated_item.get("idempotency_key"),
                        str(updated_item.get("auto_select_state") or "none"),
                        meta_json,
                        proposal_id,
                        expected_status,
                    ),
                )
                if cursor.rowcount != 1:
                    conn.rollback()
                    latest = conn.execute(
                        "SELECT * FROM proposals WHERE proposal_id = ?",
                        (proposal_id,),
                    ).fetchone()
                    return "conflict", (_row_to_dict(latest) if latest is not None else None)
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()

        self.append_event(
            {
                "event_type": event_type,
                "proposal_id": updated_item["proposal_id"],
                "dedup_key": updated_item["dedup_key"],
                "status": updated_item["status"],
                **(event_detail or {}),
            }
        )
        saved = self.get(proposal_id)
        return "ok", saved

    def record_countersign_submission(
        self,
        proposal_id: str,
        *,
        operator_id: str,
        operator_label: str,
        selected_keys: list[str] | tuple[str, ...] = (),
        text: str = "",
        idempotency_key: str | None = None,
        now: float | None = None,
    ) -> CountersignRecordResult:
        """在 SQLite ``BEGIN IMMEDIATE`` 事务内原子记录单人会签确认，防止并发点击丢票。"""
        ts = float(now if now is not None else time.time())
        clean_op_id = str(operator_id or "").strip()
        clean_op_label = str(operator_label or clean_op_id).strip() or clean_op_id
        clean_keys = [str(k).strip() for k in (selected_keys or []) if str(k or "").strip()]
        clean_text = str(text or "").strip()
        clean_idem = (str(idempotency_key or "").strip()) or None

        with self._lock:
            if not self.db_path.exists():
                return CountersignRecordResult("not_found", None, False, False, None)
            conn = sqlite3.connect(str(self.db_path), timeout=10.0, isolation_level=None)
            conn.row_factory = sqlite3.Row
            in_tx = False
            try:
                conn.execute("PRAGMA busy_timeout=10000")
                conn.execute("PRAGMA journal_mode=WAL")
                _ensure_schema(conn)
                conn.execute("BEGIN IMMEDIATE")
                in_tx = True

                row = conn.execute(
                    "SELECT * FROM proposals WHERE proposal_id = ?",
                    (proposal_id,),
                ).fetchone()
                if row is None:
                    conn.execute("ROLLBACK")
                    in_tx = False
                    return CountersignRecordResult("not_found", None, False, False, None)

                cur = _row_to_dict(row)
                if cur["status"] != "pending":
                    conn.execute("ROLLBACK")
                    in_tx = False
                    return CountersignRecordResult(
                        "conflict",
                        cur,
                        False,
                        False,
                        compute_countersign_progress(cur),
                    )

                rc = dict(cur.get("reply_context") or {})
                required_ops, label_by_op = _normalize_required_operators(rc)
                if not required_ops:
                    conn.execute("ROLLBACK")
                    in_tx = False
                    return CountersignRecordResult(
                        "conflict",
                        cur,
                        False,
                        False,
                        compute_countersign_progress(cur),
                    )

                records = _normalize_countersign_records(rc.get("countersign_records"))
                if any(r["operator_id"] == clean_op_id for r in records):
                    conn.execute("ROLLBACK")
                    in_tx = False
                    return CountersignRecordResult(
                        "already_signed",
                        cur,
                        True,
                        False,
                        compute_countersign_progress(cur),
                    )

                if clean_op_id not in set(required_ops):
                    conn.execute("ROLLBACK")
                    in_tx = False
                    return CountersignRecordResult(
                        "forbidden",
                        cur,
                        False,
                        False,
                        compute_countersign_progress(cur),
                    )

                configured_label = label_by_op.get(clean_op_id, "")
                effective_label = (
                    configured_label
                    if configured_label and configured_label != clean_op_id
                    else clean_op_label
                )
                new_record = {
                    "operator_id": clean_op_id,
                    "operator_label": effective_label,
                    "selected_keys": clean_keys,
                    "text": clean_text,
                    "signed_at": ts,
                    "idempotency_key": clean_idem,
                }
                updated_records = [*records, new_record]
                rc["countersign_records"] = updated_records

                cursor = conn.execute(
                    """
                    UPDATE proposals
                    SET reply_context_json = ?,
                        updated_at = ?
                    WHERE proposal_id = ? AND status = 'pending'
                    """,
                    (
                        json.dumps(rc, ensure_ascii=False),
                        ts,
                        proposal_id,
                    ),
                )
                if cursor.rowcount != 1:
                    conn.execute("ROLLBACK")
                    in_tx = False
                    latest = conn.execute(
                        "SELECT * FROM proposals WHERE proposal_id = ?",
                        (proposal_id,),
                    ).fetchone()
                    latest_dict = _row_to_dict(latest) if latest is not None else None
                    return CountersignRecordResult(
                        "conflict",
                        latest_dict,
                        False,
                        False,
                        compute_countersign_progress(latest_dict) if latest_dict else None,
                    )

                conn.execute("COMMIT")
                in_tx = False
            except Exception:
                if in_tx:
                    with contextlib.suppress(Exception):
                        conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

        saved_snapshot = {**cur, "reply_context": rc, "updated_at": ts}
        progress = compute_countersign_progress(saved_snapshot)
        self.append_event(
            {
                "event_type": "proposal_countersign_recorded",
                "proposal_id": proposal_id,
                "dedup_key": cur["dedup_key"],
                "status": "pending",
                "operator_id": clean_op_id,
                "operator_label": effective_label,
                "confirmed_count": progress["confirmed_count"],
                "total": progress["total"],
            }
        )
        return CountersignRecordResult(
            "ok",
            saved_snapshot,
            False,
            bool(progress["all_signed"]),
            progress,
        )

    def list_armed_auto_select(self) -> list[dict[str, Any]]:
        """O(1) 索引查询所有处于待决且已布防自动选倒计时的提案。"""
        with self._lock:
            conn = self._connect_existing()
            if conn is None:
                return []
            try:
                rows = conn.execute(
                    """
                    SELECT * FROM proposals
                    WHERE status = 'pending' AND auto_select_state = 'armed'
                    ORDER BY auto_select_at ASC, created_at ASC
                    """
                ).fetchall()
                return [_row_to_dict(r) for r in rows]
            except sqlite3.OperationalError:
                return []
            finally:
                conn.close()

    def cas_cancel_auto_select(
        self,
        proposal_id: str,
        *,
        meta: dict[str, Any],
        updated_at: float,
        event_detail: dict[str, Any] | None = None,
    ) -> tuple[str, dict[str, Any] | None]:
        """原子 CAS 取消布防中的自动选倒计时（保持原 status 不变）。"""
        with self._lock:
            conn = self._connect_existing()
            if conn is None:
                return "not_found", None
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    "SELECT * FROM proposals WHERE proposal_id = ?",
                    (proposal_id,),
                ).fetchone()
                if row is None:
                    conn.rollback()
                    return "not_found", None
                cur = _row_to_dict(row)
                if cur["status"] != "pending" or cur.get("auto_select_state") != "armed":
                    conn.rollback()
                    return "conflict", cur
                cursor = conn.execute(
                    """
                    UPDATE proposals
                    SET auto_select_state = 'cancelled',
                        auto_select_meta_json = ?,
                        updated_at = ?
                    WHERE proposal_id = ? AND status = 'pending' AND auto_select_state = 'armed'
                    """,
                    (
                        json.dumps(meta, ensure_ascii=False),
                        float(updated_at),
                        proposal_id,
                    ),
                )
                if cursor.rowcount != 1:
                    conn.rollback()
                    latest = conn.execute(
                        "SELECT * FROM proposals WHERE proposal_id = ?",
                        (proposal_id,),
                    ).fetchone()
                    return "conflict", (_row_to_dict(latest) if latest is not None else None)
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()

        self.append_event(
            {
                "event_type": "proposal_auto_select_cancelled",
                "proposal_id": proposal_id,
                "status": "pending",
                "auto_select_state": "cancelled",
                **(event_detail or {}),
            }
        )
        return "ok", self.get(proposal_id)

    def cas_trigger_auto_select(
        self,
        proposal_id: str,
        *,
        updated_item: dict[str, Any],
        event_detail: dict[str, Any] | None = None,
    ) -> tuple[str, dict[str, Any] | None]:
        """原子 CAS 到期抢占：仅当 ``status='pending' AND auto_select_state='armed'`` 时提交自动选。"""
        with self._lock:
            conn = self._connect_existing()
            if conn is None:
                return "not_found", None
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    "SELECT * FROM proposals WHERE proposal_id = ?",
                    (proposal_id,),
                ).fetchone()
                if row is None:
                    conn.rollback()
                    return "not_found", None
                cur = _row_to_dict(row)
                if cur["status"] != "pending" or cur.get("auto_select_state") != "armed":
                    conn.rollback()
                    return "conflict", cur
                res_json = (
                    json.dumps(updated_item["resolution"], ensure_ascii=False)
                    if updated_item.get("resolution") is not None
                    else None
                )
                meta_json = (
                    json.dumps(updated_item["auto_select_meta"], ensure_ascii=False)
                    if isinstance(updated_item.get("auto_select_meta"), dict)
                    else None
                )
                cursor = conn.execute(
                    """
                    UPDATE proposals
                    SET status = 'resolved',
                        auto_select_state = 'triggered',
                        selected_opt = ?,
                        resolution_json = ?,
                        auto_select_meta_json = ?,
                        last_reversible_from_state = NULL,
                        updated_at = ?
                    WHERE proposal_id = ? AND status = 'pending' AND auto_select_state = 'armed'
                    """,
                    (
                        updated_item.get("selected_opt"),
                        res_json,
                        meta_json,
                        float(updated_item["updated_at"]),
                        proposal_id,
                    ),
                )
                if cursor.rowcount != 1:
                    conn.rollback()
                    latest = conn.execute(
                        "SELECT * FROM proposals WHERE proposal_id = ?",
                        (proposal_id,),
                    ).fetchone()
                    return "conflict", (_row_to_dict(latest) if latest is not None else None)
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()

        self.append_event(
            {
                "event_type": "proposal_auto_select_triggered",
                "proposal_id": proposal_id,
                "dedup_key": updated_item["dedup_key"],
                "status": "resolved",
                "auto_select_state": "triggered",
                **(event_detail or {}),
            }
        )
        return "ok", self.get(proposal_id)

    def update_auto_select_patched_at(self, proposal_id: str, patched_at: float) -> None:
        """记录渠道倒计时卡片上次阶梯原地刷新时间戳。"""
        with self._lock:
            conn = self._connect_existing()
            if conn is None:
                return
            try:
                conn.execute(
                    """
                    UPDATE proposals
                    SET auto_select_last_patched_at = ?
                    WHERE proposal_id = ?
                    """,
                    (float(patched_at), proposal_id),
                )
                conn.commit()
            finally:
                conn.close()

    def mark_schedule_notified(self, proposal_ids: list[str], notified_at: float) -> None:
        if not proposal_ids:
            return
        with self._lock:
            conn = self._connect_existing()
            if conn is None:
                return
            try:
                placeholders = ",".join("?" for _ in proposal_ids)
                conn.execute(
                    f"UPDATE proposals SET schedule_notified_at = ? WHERE proposal_id IN ({placeholders})",
                    [notified_at, *proposal_ids],
                )
                conn.commit()
            finally:
                conn.close()
