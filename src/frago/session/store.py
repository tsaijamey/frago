"""frago session — unified SQLite WAL ontology store for `AgentSessionProcess` (+R), `SessionLifecycleState` (~R), and first-class session relations.

Physical storage cleanly separates OntoClean rigidity tiers inside a single
SQLite WAL database (`~/.frago/workbench/session-ontology.db`):
1. ``sessions`` (+R): slow-changing rigid session identity and core attributes.
2. ``session_state`` (~R): high-frequency volatile lifecycle state, turn_seq, abort_epoch, queue suspension.
3. ``session_relations``: first-class directed relations (`dispatch` | `branch` | `handoff` | `clone`).
4. ``store_meta``: schema version and one-shot idempotent migration markers.

On first open of an empty database, legacy ``session-ontology-store.json`` and
``agent-launches.json`` (plus their ``.lkg`` fallbacks) are merged and imported
in a single atomic transaction. After migration, legacy JSON files are NEVER
written again (kept strictly read-only on disk).

Layer: domain storage — imports only Python standard library, `frago.file_guard`
error types, and `frago.ontology.*`.
NEVER imports `frago.employee`, `frago.server`, or `frago.cli`.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Any

from frago.file_guard import FileGuardError, ProtectedFileReadError, lkg_path_for
from frago.ontology.runtime import (
    normalize_session_lifecycle_state,
    normalize_session_origin,
)

logger = logging.getLogger(__name__)

DEFAULT_WORKBENCH_DIR = Path.home() / ".frago" / "workbench"
DEFAULT_SESSION_DB_PATH = DEFAULT_WORKBENCH_DIR / "session-ontology.db"
# Captured once at import time as str (not Path) so pytest conftest path/HOME
# redirections never confuse redirected tmp_path DBs with the real host DB.
_REAL_HOST_DB_PATH_STR = str(DEFAULT_SESSION_DB_PATH.resolve())
_REAL_HOST_FRAGO_HOME_STR = str(DEFAULT_WORKBENCH_DIR.parent.resolve())
# Alias kept pointing to the SQLite single-database path so all existing
# `store.store_path != DEFAULT_SESSION_STORE_PATH` isolation guards work seamlessly.
DEFAULT_SESSION_STORE_PATH = DEFAULT_SESSION_DB_PATH
DEFAULT_LEGACY_STORE_JSON_PATH = DEFAULT_WORKBENCH_DIR / "session-ontology-store.json"
DEFAULT_LEGACY_LEDGER_PATH = DEFAULT_WORKBENCH_DIR / "agent-launches.json"

LEDGER_LIMIT = 4000
LEGACY_RELATION_KINDS: frozenset[str] = frozenset({"dispatch", "branch", "handoff", "clone"})
DISPATCH_PARENT_HISTORY_LIMIT = 20

DEFAULT_MAX_POOL_SIZE = 8
DEFAULT_POOL_IDLE_TIMEOUT_S = 60.0

_SCHEMA_VERSION = "4"
_MIGRATION_META_KEY = "migrated_from_json_v1"
_BACKFILL_V2_META_KEY = "backfilled_channel_conversations_v2"
_RELATIONS_VERSION_META_KEY = "relations_version"

_CHANNEL_BINDING_SPECS: tuple[tuple[str, str, str], ...] = (
    ("agy-sessions.json", "agy_conversation_id", "agy"),
    ("codex-sessions.json", "codex_session_id", "codex"),
    ("opencode-sessions.json", "opencode_session_id", "opencode"),
)
_KNOWN_CHANNEL_PREFIXES: frozenset[str] = frozenset(
    {"feishu", "lark", "email", "slack", "voice", "teams", "wechat"}
)
_GEN_SLOT_SUFFIX_RE = re.compile(r"#g\d+$")
_CHANNEL_CONV_STATES: frozenset[str] = frozenset(
    {"unbound", "active", "rollover_pending", "rolling_over", "suspended"}
)

_SESSION_STATE_V2_COLUMNS: tuple[tuple[str, str], ...] = (
    ("assistant_steps", "INTEGER NOT NULL DEFAULT 0"),
    ("tool_calls", "INTEGER NOT NULL DEFAULT 0"),
    ("context_tokens", "INTEGER NOT NULL DEFAULT 0"),
    ("context_window", "INTEGER"),
    ("watermark_updated_at", "INTEGER"),
)
_CHANNEL_CONV_V2_COLUMNS: tuple[tuple[str, str], ...] = (
    ("inflight_progress_msg_id", "TEXT"),
    ("inflight_progress_turn_marker", "TEXT"),
    ("inflight_progress_updated_at", "INTEGER"),
)
_CHANNEL_CONV_V4_COLUMNS: tuple[tuple[str, str], ...] = (
    ("outbound_channel", "TEXT"),
    ("outbound_reply_context_json", "TEXT"),
    ("outbound_employee_id", "TEXT"),
)

_SCHEMA_DDL = """
CREATE TABLE IF NOT EXISTS store_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
    session_id TEXT PRIMARY KEY,
    agent_kernel_id TEXT NOT NULL,
    origin TEXT NOT NULL DEFAULT 'terminal',
    is_worker INTEGER NOT NULL DEFAULT 0,
    cwd TEXT NOT NULL DEFAULT '',
    employee_id TEXT,
    transcript_uri TEXT NOT NULL DEFAULT '',
    prompt_head TEXT NOT NULL DEFAULT '',
    clone_depth INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL,
    extra_json TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS session_state (
    session_id TEXT PRIMARY KEY REFERENCES sessions(session_id) ON DELETE CASCADE,
    lifecycle_state TEXT NOT NULL DEFAULT 'running',
    turn_seq INTEGER NOT NULL DEFAULT 0,
    abort_epoch INTEGER NOT NULL DEFAULT 0,
    step_count INTEGER NOT NULL DEFAULT 0,
    assistant_steps INTEGER NOT NULL DEFAULT 0,
    tool_calls INTEGER NOT NULL DEFAULT 0,
    context_tokens INTEGER NOT NULL DEFAULT 0,
    context_window INTEGER,
    watermark_updated_at INTEGER,
    queue_suspended INTEGER NOT NULL DEFAULT 0,
    block_reason TEXT,
    waiting_reason TEXT,
    summary TEXT,
    updated_at INTEGER NOT NULL,
    state_extra_json TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS session_relations (
    child_session_id TEXT PRIMARY KEY REFERENCES sessions(session_id) ON DELETE CASCADE,
    parent_session_id TEXT,
    relation_kind TEXT NOT NULL,
    anchor_id TEXT,
    note TEXT,
    closed INTEGER NOT NULL DEFAULT 0,
    closed_at INTEGER,
    closed_by TEXT,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS channel_conversations (
    conv_key TEXT PRIMARY KEY,
    channel_id TEXT NOT NULL,
    chat_id TEXT NOT NULL DEFAULT '',
    chat_type TEXT NOT NULL DEFAULT '',
    thread_id TEXT,
    state TEXT NOT NULL DEFAULT 'active',
    active_session_id TEXT,
    active_generation INTEGER NOT NULL DEFAULT 1,
    slot_key TEXT NOT NULL,
    rollover_reason TEXT,
    binding_fingerprint TEXT,
    last_delivered_session_id TEXT,
    last_delivered_turn_marker TEXT,
    last_user_activity_at INTEGER,
    inflight_progress_msg_id TEXT,
    inflight_progress_turn_marker TEXT,
    inflight_progress_updated_at INTEGER,
    outbound_channel TEXT,
    outbound_reply_context_json TEXT,
    outbound_employee_id TEXT,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS channel_conversation_generations (
    conv_key TEXT NOT NULL REFERENCES channel_conversations(conv_key) ON DELETE CASCADE,
    generation INTEGER NOT NULL,
    slot_key TEXT NOT NULL,
    session_id TEXT,
    agent_kernel TEXT,
    rollover_reason TEXT,
    carry_handoff_context INTEGER NOT NULL DEFAULT 1,
    superseded_by TEXT,
    handoff_id TEXT,
    handoff_artifact_json TEXT,
    assistant_steps INTEGER NOT NULL DEFAULT 0,
    tool_calls INTEGER NOT NULL DEFAULT 0,
    context_tokens INTEGER NOT NULL DEFAULT 0,
    context_window INTEGER,
    created_at INTEGER NOT NULL,
    retired_at INTEGER,
    PRIMARY KEY (conv_key, generation)
);

CREATE INDEX IF NOT EXISTS idx_sessions_origin_worker ON sessions(origin, is_worker);
CREATE INDEX IF NOT EXISTS idx_sessions_employee ON sessions(employee_id);
CREATE INDEX IF NOT EXISTS idx_state_lifecycle ON session_state(lifecycle_state);
CREATE INDEX IF NOT EXISTS idx_state_updated ON session_state(updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_rel_parent ON session_relations(parent_session_id);
CREATE INDEX IF NOT EXISTS idx_rel_kind ON session_relations(relation_kind);
CREATE INDEX IF NOT EXISTS idx_rel_created_at ON session_relations(created_at ASC);
CREATE INDEX IF NOT EXISTS idx_rel_parent_created ON session_relations(parent_session_id, created_at ASC);
CREATE INDEX IF NOT EXISTS idx_rel_kind_created ON session_relations(relation_kind, created_at ASC);
CREATE INDEX IF NOT EXISTS idx_chan_conv_state ON channel_conversations(state);
CREATE INDEX IF NOT EXISTS idx_chan_conv_active_sid ON channel_conversations(active_session_id);
CREATE INDEX IF NOT EXISTS idx_chan_conv_updated_at ON channel_conversations(updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_chan_gen_session ON channel_conversation_generations(session_id);

CREATE TABLE IF NOT EXISTS host_resource_pressure_state (
    machine_id TEXT PRIMARY KEY,
    pressure_state TEXT NOT NULL DEFAULT 'L0_normal',
    self_memory_bytes INTEGER NOT NULL DEFAULT 0,
    total_memory_bytes INTEGER NOT NULL DEFAULT 0,
    self_memory_ratio REAL NOT NULL DEFAULT 0.0,
    external_driven_bytes INTEGER NOT NULL DEFAULT 0,
    host_free_ratio REAL NOT NULL DEFAULT 1.0,
    host_swap_used_ratio REAL NOT NULL DEFAULT 0.0,
    host_pressure_warning INTEGER NOT NULL DEFAULT 0,
    host_pressure_critical INTEGER NOT NULL DEFAULT 0,
    l0_concurrency_limit INTEGER NOT NULL DEFAULT 3,
    cft_browser_bytes INTEGER NOT NULL DEFAULT 0,
    memory_trending_down INTEGER NOT NULL DEFAULT 0,
    breakdown_json TEXT NOT NULL DEFAULT '{}',
    updated_at_ms INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS resource_admission_queue (
    queue_id TEXT PRIMARY KEY,
    dedup_key TEXT UNIQUE,
    item_kind TEXT NOT NULL,
    priority TEXT NOT NULL DEFAULT 'P4',
    status TEXT NOT NULL DEFAULT 'queued',
    payload_json TEXT NOT NULL DEFAULT '{}',
    queued_at_ms INTEGER NOT NULL,
    updated_at_ms INTEGER NOT NULL,
    enqueued_memory_ratio REAL NOT NULL DEFAULT 0.0,
    queue_reason TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_res_adm_queue_status_prio ON resource_admission_queue(status, priority, queued_at_ms ASC);
"""

_RELATION_EXTRA_KEYS: frozenset[str] = frozenset({"anchor", "note", "closed_at", "closed_by"})

# Optional subscriber hooks invoked outside SQLite write transactions whenever
# sessions enter a terminal lifecycle state (`completed`, `error`, `cancelled`).
# Eliminates reverse storage -> employee.service imports.
TerminalSessionHook = Callable[[list[tuple[str, str | None]]], None]
_TERMINAL_HOOKS_LOCK = threading.Lock()
_TERMINAL_SESSION_HOOKS: list[TerminalSessionHook] = []


def register_terminal_session_hook(hook: TerminalSessionHook) -> None:
    """Register an out-of-band callback fired when sessions enter terminal states."""
    with _TERMINAL_HOOKS_LOCK:
        if hook not in _TERMINAL_SESSION_HOOKS:
            _TERMINAL_SESSION_HOOKS.append(hook)


def unregister_terminal_session_hook(hook: TerminalSessionHook) -> None:
    """Remove a previously registered terminal-session callback."""
    with _TERMINAL_HOOKS_LOCK, contextlib.suppress(ValueError):
        _TERMINAL_SESSION_HOOKS.remove(hook)


def _notify_terminal_session_hooks(pairs: list[tuple[str, str | None]]) -> None:
    if not pairs:
        return
    with _TERMINAL_HOOKS_LOCK:
        hooks = list(_TERMINAL_SESSION_HOOKS)
    for hook in hooks:
        with contextlib.suppress(Exception):
            hook(pairs)


class StaleTurnSeqError(ValueError):
    """Raised when a late completion/transition event carries an outdated turn_seq."""


class StaleAbortEpochError(ValueError):
    """Raised when an interrupt/resume commit carries a mismatched abort_epoch."""


@dataclass
class SessionOntologyRecord:
    """Persistent domain record for an `AgentSessionProcess` and its state bindings."""

    session_id: str
    agent_kernel: str
    origin: str = "terminal"
    lifecycle_state: str = "running"
    is_worker: bool = False
    parent_session_id: str | None = None
    relation_kind: str | None = None  # dispatch | branch | handoff | clone; None for plain sessions
    clone_depth: int = 0
    created_at: int = field(default_factory=lambda: int(time.time()))
    updated_at: int = field(default_factory=lambda: int(time.time()))
    cwd: str = ""
    transcript_uri: str = ""
    step_count: int = 0
    assistant_steps: int = 0
    tool_calls: int = 0
    context_tokens: int = 0
    context_window: int | None = None
    watermark_updated_at: int | None = None
    turn_seq: int = 0
    abort_epoch: int = 0
    queue_suspended: bool = False
    block_reason: str | None = None
    employee_id: str | None = None
    prompt_head: str = ""
    summary: str | None = None
    waiting_reason: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.session_id = str(self.session_id).strip()
        self.agent_kernel = str(self.agent_kernel).strip().lower()
        self.origin = normalize_session_origin(self.origin, is_worker=self.is_worker)
        self.lifecycle_state = normalize_session_lifecycle_state(self.lifecycle_state)
        self.turn_seq = max(0, int(self.turn_seq or 0))
        self.abort_epoch = max(0, int(self.abort_epoch or 0))
        self.clone_depth = max(0, int(self.clone_depth or 0))
        self.queue_suspended = bool(self.queue_suspended)
        self.block_reason = str(self.block_reason).strip() or None if self.block_reason else None
        self.employee_id = str(self.employee_id).strip() or None if self.employee_id else None
        # 同岗分身（clone）不是通用后台 Worker：保留岗位归属、origin 不落入 worker、深度至少为 1。
        if self.relation_kind == "clone":
            self.is_worker = False
            if self.origin == "worker":
                self.origin = "terminal"
            if self.clone_depth < 1:
                self.clone_depth = 1
        elif self.is_worker or self.origin == "worker":
            self.is_worker = True
            self.origin = "worker"
        elif self.relation_kind == "dispatch":
            self.relation_kind = None

    def has_legacy_relation(self) -> bool:
        """Whether this record carries an explicit first-class session relation."""
        if self.relation_kind not in LEGACY_RELATION_KINDS:
            return False
        if self.relation_kind == "dispatch":
            return bool(self.is_worker)
        return True

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def to_legacy_entry(self) -> dict[str, Any]:
        """Convert into the standardized relation dictionary expected by callers."""
        raw_parent_at = self.extra.get("parent_updated_at")
        parent_at = (
            int(raw_parent_at)
            if isinstance(raw_parent_at, int | float) and raw_parent_at > 0
            else int(self.created_at)
        )
        legacy: dict[str, Any] = {
            "child": self.session_id,
            "parent": self.parent_session_id or None,
            "kind": self.relation_kind,
            "agent_type": self.agent_kernel,
            "cwd": self.cwd,
            "prompt_head": (self.prompt_head or "").strip()[:120],
            "at": int(self.created_at),
            "parent_updated_at": parent_at,
        }
        if self.employee_id:
            legacy["employee_id"] = self.employee_id
        if self.relation_kind == "dispatch":
            legacy["origin"] = "worker"
        elif self.relation_kind == "clone":
            legacy["origin"] = self.origin if self.origin != "worker" else "terminal"
            legacy["is_worker"] = False
            legacy["clone_depth"] = max(1, int(self.clone_depth or 1))
            if self.extra.get("label"):
                legacy["label"] = self.extra["label"]
        elif self.relation_kind == "branch":
            legacy.update(
                {
                    "anchor": self.extra.get("anchor"),
                    "note": self.extra.get("note", ""),
                    "closed_at": self.extra.get("closed_at"),
                    "closed_by": self.extra.get("closed_by"),
                }
            )
        return legacy

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SessionOntologyRecord:
        d = dict(data)
        sid = str(d.get("session_id") or d.get("child") or "").strip()
        kernel = str(
            d.get("agent_kernel")
            or d.get("agent_kernel_id")
            or d.get("agent_type")
            or d.get("agent_family")
            or "claude"
        ).strip().lower()
        origin = str(d.get("origin") or d.get("source") or "terminal")
        raw_rel_kind = d.get("relation_kind") or d.get("kind") or None
        rel_kind = str(raw_rel_kind).strip() or None if raw_rel_kind is not None else None
        clone_depth = max(0, int(d.get("clone_depth") or 0))
        if rel_kind == "clone":
            is_worker = False
            if normalize_session_origin(origin) == "worker":
                origin = "terminal"
            if clone_depth < 1:
                clone_depth = 1
        else:
            is_worker = bool(
                d.get("is_worker")
                or rel_kind == "dispatch"
                or normalize_session_origin(origin) == "worker"
            )
            if is_worker:
                origin = "worker"
        lifecycle = str(d.get("lifecycle_state") or d.get("status") or "running")
        created_at = int(d.get("created_at") or d.get("at") or time.time())
        updated_at = int(d.get("updated_at") or created_at)
        parent_id = d.get("parent_session_id") or d.get("parent") or None

        extra = dict(d.get("extra") or {})
        for key in ("anchor", "note", "closed_at", "closed_by", "label", "parent_updated_at"):
            if key in d and key not in extra:
                extra[key] = d[key]

        raw_employee = d.get("employee_id") or extra.get("employee_id")
        clean_employee = str(raw_employee).strip() or None if raw_employee else None

        return cls(
            session_id=sid,
            agent_kernel=kernel,
            origin=origin,
            lifecycle_state=lifecycle,
            is_worker=is_worker,
            parent_session_id=str(parent_id) if parent_id else None,
            relation_kind=rel_kind,
            clone_depth=clone_depth,
            created_at=created_at,
            updated_at=updated_at,
            cwd=str(d.get("cwd") or ""),
            transcript_uri=str(d.get("transcript_uri") or d.get("source_file") or ""),
            step_count=int(d.get("step_count", 0)),
            assistant_steps=max(0, int(d.get("assistant_steps") or 0)),
            tool_calls=max(0, int(d.get("tool_calls") or 0)),
            context_tokens=max(0, int(d.get("context_tokens") or 0)),
            context_window=(
                int(d["context_window"])
                if isinstance(d.get("context_window"), int | float)
                and not isinstance(d.get("context_window"), bool)
                and int(d["context_window"]) > 0
                else None
            ),
            watermark_updated_at=(
                int(d["watermark_updated_at"])
                if isinstance(d.get("watermark_updated_at"), int | float)
                and not isinstance(d.get("watermark_updated_at"), bool)
                else None
            ),
            turn_seq=max(0, int(d.get("turn_seq") or 0)),
            abort_epoch=max(0, int(d.get("abort_epoch") or 0)),
            queue_suspended=bool(d.get("queue_suspended", False)),
            block_reason=(str(d.get("block_reason")).strip() or None) if d.get("block_reason") else None,
            employee_id=clean_employee,
            prompt_head=str(d.get("prompt_head") or ""),
            summary=d.get("summary"),
            waiting_reason=d.get("waiting_reason"),
            extra=extra,
        )


def _keep_closed_branch(
    legacy_rec: SessionOntologyRecord | None,
    store_rec: SessionOntologyRecord,
) -> None:
    """Preserve closed branch metadata (`closed_at`, `closed_by`, `anchor`, `note`) during legacy migration."""
    if legacy_rec is None or store_rec is None:
        return
    if legacy_rec.relation_kind != "branch" or store_rec.relation_kind != "branch":
        return
    if not legacy_rec.extra.get("closed_at"):
        return
    if store_rec.extra.get("closed_at"):
        return
    store_rec.extra["closed_at"] = legacy_rec.extra.get("closed_at")
    store_rec.extra["closed_by"] = legacy_rec.extra.get("closed_by")
    for key in ("anchor", "note"):
        if key not in store_rec.extra and key in legacy_rec.extra:
            store_rec.extra[key] = legacy_rec.extra[key]


def _record_dispatch_parent_history(
    extra: dict[str, Any],
    previous_parent_id: str,
) -> None:
    """Preserve ordered historical dispatch callers inside ``extra``."""
    clean_prev = str(previous_parent_id or "").strip()
    if not clean_prev:
        return
    raw_history = extra.get("dispatch_parent_history")
    history: list[str] = [
        str(item).strip()
        for item in (raw_history if isinstance(raw_history, list) else [])
        if str(item).strip()
    ]
    if clean_prev not in history:
        history.append(clean_prev)
    if len(history) > DISPATCH_PARENT_HISTORY_LIMIT:
        history = history[-DISPATCH_PARENT_HISTORY_LIMIT:]
    extra["dispatch_parent_history"] = history


def _map_store_path_to_db(raw_path: Path) -> tuple[Path, Path]:
    """Map a configured store path (`.db` or legacy `.json`) to `(db_path, legacy_json_path)`."""
    if raw_path.suffix.lower() == ".json":
        if raw_path.name == "session-ontology-store.json":
            return raw_path.with_name("session-ontology.db"), raw_path
        return raw_path.with_suffix(".db"), raw_path
    return raw_path, raw_path.with_name("session-ontology-store.json")


def resolve_session_db_paths(
    store_path: Path | None = None,
    *,
    legacy_ledger_path: Path | None = None,
    legacy_store_path: Path | None = None,
) -> tuple[Path, Path, Path]:
    """Resolve `(db_path, legacy_store_json_path, legacy_ledger_json_path)` respecting env vars & test isolation."""
    explicit_custom = False
    if store_path is not None:
        db_path, inferred_legacy_store = _map_store_path_to_db(Path(store_path))
        explicit_custom = True
    else:
        env_db = os.environ.get("FRAGO_SESSION_DB_PATH", "").strip()
        env_store = os.environ.get("FRAGO_SESSION_STORE_PATH", "").strip()
        if env_db:
            db_path, inferred_legacy_store = _map_store_path_to_db(Path(env_db).expanduser())
            explicit_custom = True
        elif env_store:
            db_path, inferred_legacy_store = _map_store_path_to_db(Path(env_store).expanduser())
            explicit_custom = True
        else:
            if DEFAULT_SESSION_STORE_PATH != DEFAULT_SESSION_DB_PATH:
                db_path, inferred_legacy_store = _map_store_path_to_db(
                    Path(DEFAULT_SESSION_STORE_PATH)
                )
                explicit_custom = True
            else:
                db_path = Path(DEFAULT_SESSION_DB_PATH)
                inferred_legacy_store = (
                    Path(DEFAULT_LEGACY_STORE_JSON_PATH)
                    if db_path.parent == Path(DEFAULT_LEGACY_STORE_JSON_PATH).parent
                    else db_path.with_name("session-ontology-store.json")
                )

    resolved_legacy_store = (
        Path(legacy_store_path) if legacy_store_path is not None else inferred_legacy_store
    )

    if legacy_ledger_path is not None:
        resolved_legacy_ledger = Path(legacy_ledger_path)
    else:
        env_ledger = os.environ.get("FRAGO_LAUNCH_LEDGER_PATH", "").strip()
        if env_ledger:
            resolved_legacy_ledger = Path(env_ledger).expanduser()
        elif explicit_custom:
            resolved_legacy_ledger = db_path.with_name("agent-launches.json")
        else:
            resolved_legacy_ledger = (
                Path(DEFAULT_LEGACY_LEDGER_PATH)
                if db_path.parent == Path(DEFAULT_LEGACY_LEDGER_PATH).parent
                else db_path.with_name("agent-launches.json")
            )

    return db_path, resolved_legacy_store, resolved_legacy_ledger


def _serialize_anchor(anchor: Any) -> str | None:
    if anchor is None:
        return None
    if isinstance(anchor, str):
        return anchor
    return json.dumps(anchor, ensure_ascii=False, separators=(",", ":"))


def _deserialize_anchor(raw: str | None) -> Any:
    if raw is None:
        return None
    text = raw.strip()
    if not text:
        return None
    if text[0] in ("{", "[", '"'):
        with contextlib.suppress(json.JSONDecodeError, ValueError):
            return json.loads(text)
    return raw


def _read_legacy_json_readonly(path: Path, *, expected_type: type, allow_lkg: bool = True) -> Any:
    """Strictly read-only loader for historical JSON migration sources (with `.lkg` fallback, zero writes)."""
    candidates = (path, lkg_path_for(path)) if allow_lkg else (path,)
    for candidate in candidates:
        if not candidate.is_file():
            continue
        try:
            parsed = json.loads(candidate.read_text(encoding="utf-8"))
            if isinstance(parsed, expected_type):
                return parsed
        except Exception:
            continue
    return None


def _parse_legacy_ledger_item(item: Any) -> SessionOntologyRecord | None:
    """Parse one historical `agent-launches.json` entry safely.

    Pre-branch legacy ledger entries omitted ``kind`` and always represented
    ``dispatch`` relations; corrupt entries (non-dict, non-string child/parent,
    unknown kind) are skipped cleanly instead of breaking migration.
    """
    if not isinstance(item, dict):
        return None
    child = item.get("child")
    if not isinstance(child, str) or not child.strip():
        return None
    raw_kind = item.get("kind", "dispatch")
    if raw_kind is None:
        raw_kind = "dispatch"
    if not isinstance(raw_kind, str) or raw_kind not in LEGACY_RELATION_KINDS:
        return None
    parent = item.get("parent")
    if parent is not None and not isinstance(parent, str):
        return None
    normalized = {
        **item,
        "child": child.strip(),
        "parent": (parent or "").strip() or None,
        "kind": raw_kind,
    }
    rec = SessionOntologyRecord.from_dict(normalized)
    return rec if rec.session_id else None


def _row_to_record(row: sqlite3.Row) -> SessionOntologyRecord:
    raw_extra = row["extra_json"]
    extra: dict[str, Any] = {}
    if raw_extra:
        with contextlib.suppress(json.JSONDecodeError, ValueError):
            parsed = json.loads(raw_extra)
            if isinstance(parsed, dict):
                extra = parsed

    rel_kind = row["relation_kind"]
    parent_id = row["parent_session_id"]
    if rel_kind and row["note"] is not None:
        extra.setdefault("note", str(row["note"]))
    if rel_kind == "branch":
        anchor_val = _deserialize_anchor(row["anchor_id"])
        if anchor_val is not None:
            extra.setdefault("anchor", anchor_val)
        elif "anchor" not in extra:
            extra["anchor"] = None
        if row["note"] is not None:
            extra.setdefault("note", row["note"])
        elif "note" not in extra:
            extra["note"] = ""
        if row["closed_at"] is not None:
            extra["closed_at"] = int(row["closed_at"])
        else:
            extra.setdefault("closed_at", None)
        if row["closed_by"] is not None:
            extra["closed_by"] = str(row["closed_by"])
        else:
            extra.setdefault("closed_by", None)

    return SessionOntologyRecord(
        session_id=str(row["session_id"]),
        agent_kernel=str(row["agent_kernel_id"]),
        origin=str(row["origin"]),
        lifecycle_state=str(row["lifecycle_state"]),
        is_worker=bool(row["is_worker"]),
        parent_session_id=str(parent_id) if parent_id else None,
        relation_kind=str(rel_kind) if rel_kind else None,
        clone_depth=int(row["clone_depth"] or 0),
        created_at=int(row["created_at"]),
        updated_at=int(row["updated_at"]),
        cwd=str(row["cwd"] or ""),
        transcript_uri=str(row["transcript_uri"] or ""),
        step_count=int(row["step_count"] or 0),
        assistant_steps=int(row["assistant_steps"] or 0),
        tool_calls=int(row["tool_calls"] or 0),
        context_tokens=int(row["context_tokens"] or 0),
        context_window=(
            int(row["context_window"])
            if row["context_window"] is not None
            else None
        ),
        watermark_updated_at=(
            int(row["watermark_updated_at"])
            if row["watermark_updated_at"] is not None
            else None
        ),
        turn_seq=int(row["turn_seq"] or 0),
        abort_epoch=int(row["abort_epoch"] or 0),
        queue_suspended=bool(row["queue_suspended"]),
        block_reason=row["block_reason"],
        employee_id=row["employee_id"],
        prompt_head=str(row["prompt_head"] or ""),
        summary=row["summary"],
        waiting_reason=row["waiting_reason"],
        extra=extra,
    )


def _relation_row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    raw_extra = row["extra_json"]
    extra: dict[str, Any] = {}
    if raw_extra:
        with contextlib.suppress(json.JSONDecodeError, ValueError):
            parsed = json.loads(raw_extra)
            if isinstance(parsed, dict):
                extra = parsed

    rel_kind = str(row["relation_kind"])
    created_at = int(row["rel_created_at"] or row["created_at"])
    raw_parent_at = extra.get("parent_updated_at")
    parent_at = (
        int(raw_parent_at)
        if isinstance(raw_parent_at, int | float) and raw_parent_at > 0
        else int(row["rel_updated_at"] or created_at)
    )
    entry: dict[str, Any] = {
        "child": str(row["child_session_id"]),
        "parent": str(row["parent_session_id"]) if row["parent_session_id"] else None,
        "kind": rel_kind,
        "agent_type": str(row["agent_kernel_id"]),
        "cwd": str(row["cwd"] or ""),
        "prompt_head": (str(row["prompt_head"] or "")).strip()[:120],
        "at": created_at,
        "parent_updated_at": parent_at,
        "closed": bool(row["closed"]),
    }
    if row["employee_id"]:
        entry["employee_id"] = str(row["employee_id"])
    if rel_kind == "dispatch":
        entry["origin"] = "worker"
    elif rel_kind == "clone":
        origin_val = str(row["origin"] or "terminal")
        entry["origin"] = origin_val if origin_val != "worker" else "terminal"
        entry["is_worker"] = False
        entry["clone_depth"] = max(1, int(row["clone_depth"] or 1))
        if extra.get("label"):
            entry["label"] = extra["label"]
    elif rel_kind == "branch":
        entry["anchor"] = _deserialize_anchor(row["anchor_id"])
        entry["note"] = str(row["note"] or "")
        entry["closed_at"] = int(row["closed_at"]) if row["closed_at"] is not None else None
        entry["closed_by"] = str(row["closed_by"]) if row["closed_by"] is not None else None
    else:
        entry["origin"] = str(row["origin"] or "terminal")
        entry["closed_at"] = int(row["closed_at"]) if row["closed_at"] is not None else None
        entry["closed_by"] = str(row["closed_by"]) if row["closed_by"] is not None else None
    return entry


_SELECT_FULL_RECORD_SQL = """
SELECT
    s.session_id,
    s.agent_kernel_id,
    s.origin,
    s.is_worker,
    s.cwd,
    s.employee_id,
    s.transcript_uri,
    s.prompt_head,
    s.clone_depth,
    s.created_at,
    s.extra_json,
    st.lifecycle_state,
    st.turn_seq,
    st.abort_epoch,
    st.step_count,
    st.assistant_steps,
    st.tool_calls,
    st.context_tokens,
    st.context_window,
    st.watermark_updated_at,
    st.queue_suspended,
    st.block_reason,
    st.waiting_reason,
    st.summary,
    st.updated_at,
    st.state_extra_json,
    r.parent_session_id,
    r.relation_kind,
    r.anchor_id,
    r.note,
    r.closed,
    r.closed_at,
    r.closed_by
FROM sessions s
JOIN session_state st ON st.session_id = s.session_id
LEFT JOIN session_relations r ON r.child_session_id = s.session_id
"""

_SELECT_RELATION_SQL = """
SELECT
    r.child_session_id,
    r.parent_session_id,
    r.relation_kind,
    r.anchor_id,
    r.note,
    r.closed,
    r.closed_at,
    r.closed_by,
    r.created_at AS rel_created_at,
    r.updated_at AS rel_updated_at,
    s.agent_kernel_id,
    s.origin,
    s.cwd,
    s.employee_id,
    s.prompt_head,
    s.clone_depth,
    s.created_at,
    s.extra_json
FROM session_relations r
JOIN sessions s ON s.session_id = r.child_session_id
"""


def _parse_channel_conv_key(raw_key: str) -> tuple[str, str, str] | None:
    """Parse a bare G1 channel `conv_key` into `(channel_id, chat_id, chat_type)` or None."""
    key = str(raw_key or "").strip()
    if not key or key == "__fallback__" or key.startswith("webui-"):
        return None
    if _GEN_SLOT_SUFFIX_RE.search(key) or ":" not in key:
        return None
    parts = key.split(":")
    prefix = parts[0].strip().lower()
    if prefix not in _KNOWN_CHANNEL_PREFIXES or len(parts) < 2:
        return None
    channel_id = ":".join(parts[:-1]).strip()
    chat_id = parts[-1].strip()
    if not channel_id or not chat_id:
        return None
    if chat_id.startswith("oc_"):
        chat_type = "group"
    elif chat_id.startswith("ou_") or prefix in ("email", "voice"):
        chat_type = "p2p"
    else:
        chat_type = ""
    return channel_id, chat_id, chat_type


def _parse_timestamp_int(raw: Any, default: int) -> int:
    if isinstance(raw, bool) or raw is None:
        return default
    if isinstance(raw, int | float):
        val = int(raw)
        if val <= 0:
            return default
        return val // 1000 if val > 10_000_000_000 else val
    text = str(raw).strip()
    if not text:
        return default
    with contextlib.suppress(ValueError):
        num = float(text)
        if num > 0:
            val = int(num)
            return val // 1000 if val > 10_000_000_000 else val
    with contextlib.suppress(ValueError):
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        return max(1, int(dt.timestamp()))
    return default


def _table_column_names(conn: sqlite3.Connection, table: str) -> set[str]:
    return {
        str(row[1])
        for row in conn.execute(f"PRAGMA table_info({table})").fetchall()
    }


def _opt_non_neg_int(val: Any, default: int = 0) -> int:
    if val is None or isinstance(val, bool):
        return default
    if isinstance(val, int | float):
        return max(0, int(val))
    try:
        return max(0, int(float(str(val).strip())))
    except ValueError:
        return default


def _opt_nullable_int(val: Any) -> int | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, int | float):
        return int(val)
    text = str(val).strip()
    if not text:
        return None
    try:
        return int(float(text))
    except ValueError:
        return None


def _opt_nullable_str(val: Any) -> str | None:
    if val is None:
        return None
    text = str(val).strip()
    return text or None


@dataclass
class _PooledConn:
    """Metadata for a connection managed by :class:`SessionOntologyStore`'s bounded pool."""

    conn: sqlite3.Connection
    db_ino: int | None
    last_used: float
    last_seen_dv: int
    generation: int


class SessionOntologyStore:
    """Thread-safe and multi-process-safe SQLite WAL single-database store for session ontology records."""

    def __init__(
        self,
        store_path: Path | None = None,
        *,
        legacy_ledger_path: Path | None = None,
        legacy_store_path: Path | None = None,
        bindings_root: Path | None = None,
        max_pool_size: int = DEFAULT_MAX_POOL_SIZE,
        pool_idle_timeout_s: float = DEFAULT_POOL_IDLE_TIMEOUT_S,
    ) -> None:
        db_path, resolved_legacy_store, resolved_legacy_ledger = resolve_session_db_paths(
            store_path,
            legacy_ledger_path=legacy_ledger_path,
            legacy_store_path=legacy_store_path,
        )
        self.db_path = db_path
        self.store_path = db_path
        self.legacy_store_path = resolved_legacy_store
        self.legacy_ledger_path = resolved_legacy_ledger
        self._bindings_root = Path(bindings_root) if bindings_root is not None else None

        self._pool_max_size = max(1, int(max_pool_size))
        self._pool_idle_timeout_s = max(0.05, float(pool_idle_timeout_s))
        self._pool_semaphore = threading.BoundedSemaphore(self._pool_max_size)
        self._pool_lock = threading.Lock()
        self._idle_conns: list[_PooledConn] = []
        self._active_conns: set[sqlite3.Connection] = set()
        self._pool_generation = 0
        self._compat_conn: sqlite3.Connection | None = None
        self._compat_conn_ino: int | None = None

        self._init_lock = threading.Lock()
        self._initialized = False
        self._write_gen_lock = threading.Lock()
        self._local_write_gen = 0
        self._external_write_gen = 0
        self._last_disk_sig: tuple[tuple[int, int, int] | None, tuple[int, int, int] | None] | None = None

    @staticmethod
    def _file_sig(path: Path) -> tuple[int, int, int] | None:
        try:
            st = os.stat(path)
            return (st.st_mtime_ns, st.st_size, st.st_ino)
        except OSError:
            return None

    def _bump_write_gen(self) -> None:
        with self._write_gen_lock:
            self._local_write_gen += 1

    @staticmethod
    def _bump_relations_version_unlocked(conn: sqlite3.Connection) -> None:
        """Atomically increment ``store_meta['relations_version']`` inside an active SQLite write tx.

        Follows OntoClean ``+R`` / ``~R`` separation: bumped ONLY when rigid lineage
        (``session_relations``, ``sessions.origin``, ``sessions.is_worker``,
        ``sessions.clone_depth``, or ``sessions.employee_id``) changes. High-frequency
        volatile ``session_state`` writes NEVER touch this counter.
        """
        conn.execute(
            """
            INSERT INTO store_meta(key, value) VALUES (?, '1')
            ON CONFLICT(key) DO UPDATE SET value = CAST(CAST(value AS INTEGER) + 1 AS TEXT)
            """,
            (_RELATIONS_VERSION_META_KEY,),
        )

    @staticmethod
    def _record_affects_relations_version(
        existing: SessionOntologyRecord | None,
        record: SessionOntologyRecord,
    ) -> bool:
        """Return True iff persisting *record* modifies rigid origin/worker/relation metadata."""
        if existing is None:
            return True
        if (
            existing.origin != record.origin
            or existing.is_worker != record.is_worker
            or existing.parent_session_id != record.parent_session_id
            or existing.relation_kind != record.relation_kind
            or existing.clone_depth != record.clone_depth
            or existing.employee_id != record.employee_id
        ):
            return True
        for key in ("anchor", "note", "closed_at", "closed_by", "parent_updated_at"):
            if existing.extra.get(key) != record.extra.get(key):
                return True
        return False

    def pool_stats(self) -> dict[str, int]:
        """Return bounded SQLite connection pool occupancy metrics (diagnostic/test helper)."""
        with self._pool_lock:
            idle = len(self._idle_conns)
            active = len(self._active_conns)
            compat = 1 if self._compat_conn is not None else 0
            return {
                "max_size": self._pool_max_size,
                "idle": idle,
                "active": active,
                "compat": compat,
                "total": idle + active + compat,
            }

    def evict_idle_connections(self, max_idle_s: float | None = None) -> int:
        """Close pooled connections that have been idle longer than *max_idle_s*."""
        cutoff = self._pool_idle_timeout_s if max_idle_s is None else max(0.0, float(max_idle_s))
        now = time.monotonic()
        to_close: list[sqlite3.Connection] = []
        with self._pool_lock:
            kept: list[_PooledConn] = []
            for entry in self._idle_conns:
                if (now - entry.last_used) >= cutoff:
                    to_close.append(entry.conn)
                else:
                    kept.append(entry)
            self._idle_conns = kept
        for conn in to_close:
            with contextlib.suppress(Exception):
                conn.close()
        return len(to_close)

    def close(self) -> None:
        """Close all pooled and compatibility SQLite connections opened by this store instance."""
        to_close: list[sqlite3.Connection] = []
        with self._pool_lock:
            self._pool_generation += 1
            while self._idle_conns:
                to_close.append(self._idle_conns.pop().conn)
            if self._compat_conn is not None:
                to_close.append(self._compat_conn)
                self._compat_conn = None
                self._compat_conn_ino = None
        with self._init_lock:
            self._initialized = False
        for conn in to_close:
            with contextlib.suppress(Exception):
                conn.close()

    def __del__(self) -> None:
        with contextlib.suppress(Exception):
            self.close()

    def _open_connection(self) -> sqlite3.Connection:
        if (
            os.environ.get("PYTEST_CURRENT_TEST")
            and str(self.db_path.resolve()) == _REAL_HOST_DB_PATH_STR
        ):
            raise RuntimeError(
                f"Refusing to open real host SQLite session store during pytest: {self.db_path}"
            )
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        last_err: Exception | None = None
        for attempt in range(25):
            conn: sqlite3.Connection | None = None
            try:
                conn = sqlite3.connect(
                    str(self.db_path),
                    timeout=10.0,
                    isolation_level=None,
                    check_same_thread=False,
                )
                conn.row_factory = sqlite3.Row
                # MUST set busy_timeout BEFORE journal_mode=WAL so concurrent cold opens wait cleanly.
                conn.execute("PRAGMA busy_timeout=10000;")
                conn.execute("PRAGMA journal_mode=WAL;")
                conn.execute("PRAGMA synchronous=NORMAL;")
                conn.execute("PRAGMA foreign_keys=ON;")
                return conn
            except sqlite3.OperationalError as exc:
                if conn is not None:
                    with contextlib.suppress(Exception):
                        conn.close()
                msg = str(exc).lower()
                if ("locked" in msg or "busy" in msg) and attempt < 24:
                    last_err = exc
                    time.sleep(0.01 * min(attempt + 1, 10))
                    continue
                raise ProtectedFileReadError(
                    f"Refusing destructive reset because SQLite session store {self.db_path} is unreadable/corrupt: {exc}"
                ) from exc
            except sqlite3.DatabaseError as exc:
                if conn is not None:
                    with contextlib.suppress(Exception):
                        conn.close()
                raise ProtectedFileReadError(
                    f"Refusing destructive reset because SQLite session store {self.db_path} is unreadable/corrupt: {exc}"
                ) from exc
        raise FileGuardError(f"SQLite open busy timeout on {self.db_path}: {last_err}")

    def _release_pooled_entry(self, entry: _PooledConn, *, broken: bool = False) -> None:
        conn = entry.conn
        if not broken:
            try:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
            except Exception:
                broken = True
        if not broken:
            cur_sig = self._file_sig(self.db_path)
            cur_ino = cur_sig[2] if cur_sig is not None else None
            if (
                entry.db_ino is not None
                and cur_ino is not None
                and cur_ino != entry.db_ino
            ):
                broken = True
            elif cur_ino is not None:
                entry.db_ino = cur_ino

        now = time.monotonic()
        to_close: list[sqlite3.Connection] = []
        with self._pool_lock:
            self._active_conns.discard(conn)
            if (
                not broken
                and entry.generation == self._pool_generation
                and len(self._idle_conns) < self._pool_max_size
            ):
                entry.last_used = now
                self._idle_conns.append(entry)
            else:
                to_close.append(conn)
            while (
                self._idle_conns
                and (now - self._idle_conns[0].last_used) >= self._pool_idle_timeout_s
            ):
                to_close.append(self._idle_conns.pop(0).conn)

        for stale_conn in to_close:
            with contextlib.suppress(Exception):
                stale_conn.close()

    @contextlib.contextmanager
    def _borrow_entry(self) -> Iterator[_PooledConn]:
        """Borrow a pooled connection entry with hard upper bound, inode verification, and idle eviction."""
        if not self._pool_semaphore.acquire(timeout=30.0):
            raise FileGuardError(
                f"Timed out waiting for SQLite connection pool slot on {self.db_path}"
            )
        entry: _PooledConn | None = None
        broken = False
        try:
            now = time.monotonic()
            cur_sig = self._file_sig(self.db_path)
            cur_ino = cur_sig[2] if cur_sig is not None else None
            to_close: list[sqlite3.Connection] = []
            with self._pool_lock:
                gen = self._pool_generation
                while (
                    self._idle_conns
                    and (now - self._idle_conns[0].last_used) >= self._pool_idle_timeout_s
                ):
                    to_close.append(self._idle_conns.pop(0).conn)
                while self._idle_conns:
                    cand = self._idle_conns.pop()
                    if cand.generation != gen or (
                        cur_ino is not None
                        and cand.db_ino is not None
                        and cand.db_ino != cur_ino
                    ):
                        to_close.append(cand.conn)
                        continue
                    entry = cand
                    self._active_conns.add(entry.conn)
                    break
            for stale_conn in to_close:
                with contextlib.suppress(Exception):
                    stale_conn.close()

            if entry is None:
                conn = self._open_connection()
                try:
                    sig = self._file_sig(self.db_path)
                    db_ino = sig[2] if sig is not None else None
                    dv_row = conn.execute("PRAGMA data_version").fetchone()
                    init_dv = int(dv_row[0]) if dv_row is not None else 0
                except BaseException:
                    with contextlib.suppress(Exception):
                        conn.close()
                    raise
                with self._pool_lock:
                    entry = _PooledConn(
                        conn=conn,
                        db_ino=db_ino,
                        last_used=time.monotonic(),
                        last_seen_dv=init_dv,
                        generation=self._pool_generation,
                    )
                    self._active_conns.add(conn)

            if not self._initialized:
                try:
                    self._ensure_initialized(entry.conn)
                    sig_after = self._file_sig(self.db_path)
                    if sig_after is not None:
                        entry.db_ino = sig_after[2]
                except BaseException:
                    broken = True
                    raise

            yield entry
        finally:
            if entry is not None:
                self._release_pooled_entry(entry, broken=broken)
            self._pool_semaphore.release()

    @contextlib.contextmanager
    def _borrow_conn(self) -> Iterator[sqlite3.Connection]:
        """Borrow a SQLite connection from the bounded LIFO pool and return it cleanly on exit."""
        with self._borrow_entry() as entry:
            yield entry.conn

    def _get_conn(self) -> sqlite3.Connection:
        """Deprecated single-connection compatibility shim (for legacy tests).

        All production code MUST use ``with self._borrow_conn() as conn:``.
        Never allocates per-thread connections; maintains at most one tracked
        compatibility connection that is closed on :meth:`close`.
        """
        cur_sig = self._file_sig(self.db_path)
        cur_ino = cur_sig[2] if cur_sig is not None else None
        stale: sqlite3.Connection | None = None
        with self._pool_lock:
            conn = self._compat_conn
            if (
                conn is not None
                and cur_ino is not None
                and self._compat_conn_ino is not None
                and cur_ino != self._compat_conn_ino
            ):
                stale = conn
                self._compat_conn = None
                self._compat_conn_ino = None
                conn = None
        if stale is not None:
            with contextlib.suppress(Exception):
                stale.close()
        if conn is None:
            new_conn = self._open_connection()
            sig = self._file_sig(self.db_path)
            new_ino = sig[2] if sig is not None else None
            replaced: sqlite3.Connection | None = None
            with self._pool_lock:
                if self._compat_conn is None:
                    self._compat_conn = new_conn
                    self._compat_conn_ino = new_ino
                    conn = new_conn
                else:
                    replaced = new_conn
                    conn = self._compat_conn
            if replaced is not None:
                with contextlib.suppress(Exception):
                    replaced.close()
        if not self._initialized:
            self._ensure_initialized(conn)
            sig_after = self._file_sig(self.db_path)
            if sig_after is not None:
                with self._pool_lock:
                    if self._compat_conn is conn:
                        self._compat_conn_ino = sig_after[2]
        return conn

    @contextlib.contextmanager
    def _write_tx(self, conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
        """Execute an atomic ``BEGIN IMMEDIATE`` SQLite write transaction with transient busy retry."""
        retries = 0
        while True:
            try:
                conn.execute("BEGIN IMMEDIATE")
                break
            except sqlite3.OperationalError as exc:
                msg = str(exc).lower()
                if ("locked" in msg or "busy" in msg) and retries < 25:
                    retries += 1
                    time.sleep(0.01 * min(retries, 10))
                    continue
                raise FileGuardError(f"SQLite write transaction failed on {self.db_path}: {exc}") from exc
        try:
            yield conn
            conn.execute("COMMIT")
            self._bump_write_gen()
        except Exception:
            with contextlib.suppress(Exception):
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
            raise

    def _ensure_v2_columns(self, conn: sqlite3.Connection) -> None:
        """Idempotently add schema v2 columns onto pre-existing v1 tables."""
        state_cols = _table_column_names(conn, "session_state")
        for col_name, col_ddl in _SESSION_STATE_V2_COLUMNS:
            if col_name not in state_cols:
                conn.execute(
                    f"ALTER TABLE session_state ADD COLUMN {col_name} {col_ddl}"
                )
        chan_cols = _table_column_names(conn, "channel_conversations")
        for col_name, col_ddl in (*_CHANNEL_CONV_V2_COLUMNS, *_CHANNEL_CONV_V4_COLUMNS):
            if col_name not in chan_cols:
                conn.execute(
                    f"ALTER TABLE channel_conversations ADD COLUMN {col_name} {col_ddl}"
                )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_chan_conv_updated_at ON channel_conversations(updated_at DESC)"
        )

    def _resolve_bindings_root_for_backfill(self) -> Path | None:
        """Resolve `*-sessions.json` root while strictly guarding against host `~/.frago/` leakage in tests."""
        if self._bindings_root is not None:
            return self._bindings_root
        real_host_db = Path(_REAL_HOST_DB_PATH_STR)
        real_frago_home = Path(_REAL_HOST_FRAGO_HOME_STR)
        db_resolved = self.db_path.resolve()
        is_real_host_db = (
            db_resolved == real_host_db
            and not os.environ.get("PYTEST_CURRENT_TEST")
            and self.store_path == DEFAULT_SESSION_STORE_PATH
        )
        if is_real_host_db:
            return real_frago_home
        candidate = (
            db_resolved.parent.parent
            if db_resolved.parent.name == "workbench"
            else db_resolved.parent
        )
        try:
            candidate.relative_to(real_frago_home)
            return None
        except ValueError:
            return candidate

    def _reconcile_g1_binding_unlocked(
        self,
        conn: sqlite3.Connection,
        *,
        conv_key: str,
        session_id: str,
        kernel: str,
        now_ts: int,
    ) -> None:
        """Repair an active bare G1 slot from its own kernel's current binding."""
        row = conn.execute(
            """
            SELECT c.active_session_id, g.session_id, g.agent_kernel
            FROM channel_conversations c
            JOIN channel_conversation_generations g ON g.conv_key = c.conv_key
            WHERE c.conv_key = ? AND c.active_generation = 1
                AND c.slot_key = c.conv_key AND c.state IN ('active', 'unbound', 'rollover_pending')
                AND g.generation = 1 AND g.slot_key = c.conv_key AND g.retired_at IS NULL
            """,
            (conv_key,),
        ).fetchone()
        if row is None or row["agent_kernel"] not in (None, "", kernel):
            return
        if not row["agent_kernel"] and row["session_id"] not in (None, "", session_id):
            return
        if row["active_session_id"] not in (None, "", row["session_id"], session_id):
            return
        if row["active_session_id"] == row["session_id"] == session_id and row["agent_kernel"] == kernel:
            return

        # A different native session must not inherit the retired session's watermark.
        watermark = conn.execute(
            """
            SELECT st.assistant_steps, st.tool_calls, st.context_tokens, st.context_window
            FROM sessions s JOIN session_state st ON st.session_id = s.session_id
            WHERE s.session_id = ? AND s.agent_kernel_id = ?
            """,
            (session_id, kernel),
        ).fetchone()
        conn.execute(
            "UPDATE channel_conversations SET active_session_id = ?, updated_at = ? WHERE conv_key = ?",
            (session_id, now_ts, conv_key),
        )
        conn.execute(
            """
            UPDATE channel_conversation_generations
            SET session_id = ?, agent_kernel = ?, assistant_steps = ?, tool_calls = ?,
                context_tokens = ?, context_window = ?
            WHERE conv_key = ? AND generation = 1
            """,
            (
                session_id,
                kernel,
                int(watermark["assistant_steps"] or 0) if watermark else 0,
                int(watermark["tool_calls"] or 0) if watermark else 0,
                int(watermark["context_tokens"] or 0) if watermark else 0,
                watermark["context_window"] if watermark else None,
                conv_key,
            ),
        )

    def _backfill_channel_conversations_unlocked(
        self,
        conn: sqlite3.Connection,
        *,
        bindings_root: Path | None,
        reconcile_only: bool = False,
    ) -> int:
        """Losslessly backfill G1 (`generation=1`, `slot_key=conv_key`) rows from binding JSONs and known channel sessions."""
        now_ts = int(time.time())
        inserted = 0

        def _seed_g1(
            *,
            conv_key: str,
            session_id: str | None,
            agent_kernel: str | None,
            created_at: int,
            assistant_steps: int = 0,
            tool_calls: int = 0,
            context_tokens: int = 0,
            context_window: int | None = None,
        ) -> None:
            nonlocal inserted
            parsed = _parse_channel_conv_key(conv_key)
            if parsed is None:
                return
            channel_id, chat_id, chat_type = parsed
            clean_sid = _opt_nullable_str(session_id)
            clean_kernel = _opt_nullable_str(agent_kernel)
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO channel_conversations(
                    conv_key, channel_id, chat_id, chat_type, thread_id,
                    state, active_session_id, active_generation, slot_key,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, NULL, 'active', ?, 1, ?, ?, ?)
                """,
                (
                    conv_key,
                    channel_id,
                    chat_id,
                    chat_type,
                    clean_sid,
                    conv_key,
                    created_at,
                    created_at,
                ),
            )
            if cur.rowcount and cur.rowcount > 0:
                inserted += 1
            elif clean_sid:
                # Backfill missing active_session_id on a pre-existing G1 row without touching G2+.
                conn.execute(
                    """
                    UPDATE channel_conversations
                    SET active_session_id = ?, updated_at = ?
                    WHERE conv_key = ? AND active_generation = 1 AND (active_session_id IS NULL OR active_session_id = '')
                    """,
                    (clean_sid, now_ts, conv_key),
                )
            conn.execute(
                """
                INSERT OR IGNORE INTO channel_conversation_generations(
                    conv_key, generation, slot_key, session_id, agent_kernel,
                    carry_handoff_context, assistant_steps, tool_calls,
                    context_tokens, context_window, created_at
                ) VALUES (?, 1, ?, ?, ?, 1, ?, ?, ?, ?, ?)
                """,
                (
                    conv_key,
                    conv_key,
                    clean_sid,
                    clean_kernel,
                    max(0, int(assistant_steps or 0)),
                    max(0, int(tool_calls or 0)),
                    max(0, int(context_tokens or 0)),
                    context_window,
                    created_at,
                ),
            )

        # 1. Existing channel sessions in SQLite (covers coreagent and already-registered kernels)
        rows = () if reconcile_only else conn.execute(
            """
            SELECT
                s.session_id,
                s.agent_kernel_id,
                s.created_at,
                s.extra_json,
                st.assistant_steps,
                st.tool_calls,
                st.context_tokens,
                st.context_window
            FROM sessions s
            JOIN session_state st ON st.session_id = s.session_id
            WHERE s.origin = 'channel' OR s.extra_json LIKE '%"conv_key"%'
            ORDER BY st.updated_at DESC, s.created_at DESC
            """
        ).fetchall()
        for row in rows:
            raw_extra = row["extra_json"]
            if not raw_extra:
                continue
            extra: Any = None
            with contextlib.suppress(json.JSONDecodeError, ValueError):
                extra = json.loads(raw_extra)
            if not isinstance(extra, dict):
                continue
            conv_key = str(extra.get("conv_key") or extra.get("FRAGO_CONV_KEY") or "").strip()
            if not conv_key:
                continue
            _seed_g1(
                conv_key=conv_key,
                session_id=str(row["session_id"]),
                agent_kernel=str(row["agent_kernel_id"] or ""),
                created_at=_parse_timestamp_int(row["created_at"], now_ts),
                assistant_steps=int(row["assistant_steps"] or 0),
                tool_calls=int(row["tool_calls"] or 0),
                context_tokens=int(row["context_tokens"] or 0),
                context_window=(
                    int(row["context_window"])
                    if row["context_window"] is not None
                    else None
                ),
            )

        # 2. Binding JSON files (agy-sessions.json, codex-sessions.json, opencode-sessions.json)
        if bindings_root is not None and bindings_root.is_dir():
            for filename, id_field, kernel in _CHANNEL_BINDING_SPECS:
                binding_path = bindings_root / filename
                if not binding_path.is_file():
                    continue
                live_bindings = _read_legacy_json_readonly(
                    binding_path, expected_type=dict, allow_lkg=False
                )
                raw_bindings = live_bindings
                if live_bindings is None and not reconcile_only:
                    raw_bindings = _read_legacy_json_readonly(binding_path, expected_type=dict)
                if not isinstance(raw_bindings, dict):
                    continue
                for raw_key, entry in raw_bindings.items():
                    if not isinstance(raw_key, str) or not isinstance(entry, dict):
                        continue
                    native_sid = entry.get(id_field)
                    if not isinstance(native_sid, str) or not native_sid.strip():
                        continue
                    ts = _parse_timestamp_int(
                        entry.get("bound_at")
                        or entry.get("claimed_at")
                        or entry.get("created_at")
                        or entry.get("updated_at"),
                        now_ts,
                    )
                    if not reconcile_only:
                        _seed_g1(
                            conv_key=raw_key.strip(),
                            session_id=native_sid.strip(),
                            agent_kernel=kernel,
                            created_at=ts,
                        )
                    # A last-known-good fallback can seed a missing row, but is not
                    # current evidence for replacing an existing active binding.
                    if live_bindings is not None:
                        self._reconcile_g1_binding_unlocked(
                            conn,
                            conv_key=raw_key.strip(),
                            session_id=native_sid.strip(),
                            kernel=kernel,
                            now_ts=now_ts,
                        )

        return inserted

    def _run_v2_migration_if_needed(self, conn: sqlite3.Connection) -> None:
        """Idempotently upgrade schema_version to v3 (v2 G1 backfill + v3 relation indexes/meta)."""
        bindings_root = self._resolve_bindings_root_for_backfill()
        with self._write_tx(conn):
            in_tx = {
                str(r[0]): str(r[1])
                for r in conn.execute(
                    "SELECT key, value FROM store_meta WHERE key IN ('schema_version', ?, ?)",
                    (_BACKFILL_V2_META_KEY, _RELATIONS_VERSION_META_KEY),
                ).fetchall()
            }
            if (
                in_tx.get("schema_version") == _SCHEMA_VERSION
                and _BACKFILL_V2_META_KEY in in_tx
                and _RELATIONS_VERSION_META_KEY in in_tx
            ):
                # A still-running legacy server may have rotated the binding after a
                # new CLI created the migration marker but before this process started.
                self._backfill_channel_conversations_unlocked(
                    conn, bindings_root=bindings_root, reconcile_only=True
                )
                return
            self._ensure_v2_columns(conn)
            conn.execute(
                "INSERT OR IGNORE INTO store_meta(key, value) VALUES (?, '0')",
                (_RELATIONS_VERSION_META_KEY,),
            )
            conn.execute(
                "INSERT OR REPLACE INTO store_meta(key, value) VALUES (?, ?)",
                ("schema_version", _SCHEMA_VERSION),
            )
            if _BACKFILL_V2_META_KEY not in in_tx:
                self._backfill_channel_conversations_unlocked(
                    conn, bindings_root=bindings_root
                )
                conn.execute(
                    "INSERT OR REPLACE INTO store_meta(key, value) VALUES (?, ?)",
                    (_BACKFILL_V2_META_KEY, str(int(time.time()))),
                )
            else:
                self._backfill_channel_conversations_unlocked(
                    conn, bindings_root=bindings_root, reconcile_only=True
                )

    def _ensure_initialized(self, conn: sqlite3.Connection) -> None:
        with self._init_lock:
            if self._initialized:
                return
            ddl_statements = [s.strip() for s in _SCHEMA_DDL.split(";") if s.strip()]
            try:
                with self._write_tx(conn):
                    for stmt in ddl_statements:
                        conn.execute(stmt)
                    self._ensure_v2_columns(conn)
                    conn.execute(
                        "INSERT OR IGNORE INTO store_meta(key, value) VALUES (?, '0')",
                        (_RELATIONS_VERSION_META_KEY,),
                    )
            except sqlite3.DatabaseError as exc:
                raise ProtectedFileReadError(
                    f"Refusing destructive reset because SQLite session store {self.db_path} failed schema init: {exc}"
                ) from exc
            self._run_legacy_migration_if_needed(conn)
            self._run_v2_migration_if_needed(conn)
            self._initialized = True

    def _run_legacy_migration_if_needed(self, conn: sqlite3.Connection) -> None:
        """One-shot idempotent import from historical JSON store + legacy ledger (strictly read-only on old files)."""
        row = conn.execute(
            "SELECT value FROM store_meta WHERE key = ?",
            (_MIGRATION_META_KEY,),
        ).fetchone()
        if row is not None:
            return

        with self._write_tx(conn):
            row_in_tx = conn.execute(
                "SELECT value FROM store_meta WHERE key = ?",
                (_MIGRATION_META_KEY,),
            ).fetchone()
            if row_in_tx is not None:
                return

            conn.execute(
                "INSERT OR REPLACE INTO store_meta(key, value) VALUES (?, ?)",
                ("schema_version", _SCHEMA_VERSION),
            )

            merged = self._load_legacy_records_readonly(
                legacy_store_path=self.legacy_store_path,
                legacy_ledger_path=self.legacy_ledger_path,
            )
            if merged:
                for rec in merged.values():
                    self._upsert_full_record_unlocked(conn, rec, overwrite=False)
                self._bump_relations_version_unlocked(conn)

            conn.execute(
                "INSERT OR REPLACE INTO store_meta(key, value) VALUES (?, ?)",
                (_MIGRATION_META_KEY, str(int(time.time()))),
            )

    @staticmethod
    def _load_legacy_records_readonly(
        *,
        legacy_store_path: Path | None,
        legacy_ledger_path: Path | None,
    ) -> dict[str, SessionOntologyRecord]:
        records: dict[str, SessionOntologyRecord] = {}

        if legacy_ledger_path is not None:
            raw_legacy = _read_legacy_json_readonly(legacy_ledger_path, expected_type=list)
            if isinstance(raw_legacy, list):
                for item in raw_legacy:
                    rec = _parse_legacy_ledger_item(item)
                    if rec is not None:
                        records[rec.session_id] = rec

        if legacy_store_path is not None:
            raw_store = _read_legacy_json_readonly(legacy_store_path, expected_type=dict)
            if isinstance(raw_store, dict):
                raw_items = raw_store.get("sessions", {})
                if isinstance(raw_items, dict):
                    for sid, val in raw_items.items():
                        if isinstance(val, dict):
                            rec = SessionOntologyRecord.from_dict(val)
                            if not rec.session_id and sid:
                                rec.session_id = str(sid).strip()
                            if rec.session_id:
                                _keep_closed_branch(records.get(rec.session_id), rec)
                                records[rec.session_id] = rec
                elif isinstance(raw_items, list):
                    for val in raw_items:
                        if isinstance(val, dict):
                            rec = SessionOntologyRecord.from_dict(val)
                            if rec.session_id:
                                _keep_closed_branch(records.get(rec.session_id), rec)
                                records[rec.session_id] = rec

        return records

    def import_legacy_ledger_once(self, ledger_path: Path) -> int:
        """Strictly read-only idempotent import of an external legacy JSON ledger (used for redirected test paths)."""
        if not ledger_path.is_file():
            return 0
        sig = self._file_sig(ledger_path)
        if sig is None:
            return 0
        meta_key = f"imported_legacy_ledger:{ledger_path}:{sig[0]}:{sig[1]}"
        with self._borrow_conn() as conn:
            if conn.execute("SELECT 1 FROM store_meta WHERE key = ?", (meta_key,)).fetchone():
                return 0
            raw_legacy = _read_legacy_json_readonly(ledger_path, expected_type=list)
            if not isinstance(raw_legacy, list):
                return 0
            imported = 0
            with self._write_tx(conn):
                if conn.execute("SELECT 1 FROM store_meta WHERE key = ?", (meta_key,)).fetchone():
                    return 0
                for item in raw_legacy:
                    rec = _parse_legacy_ledger_item(item)
                    if rec is None:
                        continue
                    existing = self._get_unlocked(conn, rec.session_id)
                    if existing is None:
                        self._upsert_full_record_unlocked(conn, rec, overwrite=True)
                        imported += 1
                    else:
                        # Merge missing branch close/anchor if legacy carries it
                        _keep_closed_branch(rec, existing)
                        self._upsert_full_record_unlocked(conn, existing, overwrite=True)
                if imported > 0 or raw_legacy:
                    self._bump_relations_version_unlocked(conn)
                conn.execute(
                    "INSERT OR REPLACE INTO store_meta(key, value) VALUES (?, ?)",
                    (meta_key, str(int(time.time()))),
                )
            return imported

    def _upsert_full_record_unlocked(
        self,
        conn: sqlite3.Connection,
        rec: SessionOntologyRecord,
        *,
        overwrite: bool = True,
    ) -> None:
        """Write a `SessionOntologyRecord` across the three physical tables (+R, ~R, relations)."""
        clean_extra = {k: v for k, v in rec.extra.items() if k not in _RELATION_EXTRA_KEYS}
        extra_json = json.dumps(clean_extra, ensure_ascii=False, separators=(",", ":"))
        now_ts = int(rec.updated_at or time.time())
        created_ts = int(rec.created_at or now_ts)

        if overwrite:
            conn.execute(
                """
                INSERT INTO sessions(
                    session_id, agent_kernel_id, origin, is_worker, cwd,
                    employee_id, transcript_uri, prompt_head, clone_depth,
                    created_at, extra_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(session_id) DO UPDATE SET
                    agent_kernel_id = excluded.agent_kernel_id,
                    origin = excluded.origin,
                    is_worker = excluded.is_worker,
                    cwd = excluded.cwd,
                    employee_id = excluded.employee_id,
                    transcript_uri = excluded.transcript_uri,
                    prompt_head = excluded.prompt_head,
                    clone_depth = excluded.clone_depth,
                    created_at = excluded.created_at,
                    extra_json = excluded.extra_json
                """,
                (
                    rec.session_id,
                    rec.agent_kernel,
                    rec.origin,
                    1 if rec.is_worker else 0,
                    rec.cwd,
                    rec.employee_id,
                    rec.transcript_uri,
                    rec.prompt_head,
                    rec.clone_depth,
                    created_ts,
                    extra_json,
                ),
            )
            conn.execute(
                """
                INSERT INTO session_state(
                    session_id, lifecycle_state, turn_seq, abort_epoch,
                    step_count, assistant_steps, tool_calls, context_tokens,
                    context_window, watermark_updated_at,
                    queue_suspended, block_reason, waiting_reason,
                    summary, updated_at, state_extra_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '{}')
                ON CONFLICT(session_id) DO UPDATE SET
                    lifecycle_state = excluded.lifecycle_state,
                    turn_seq = excluded.turn_seq,
                    abort_epoch = excluded.abort_epoch,
                    step_count = excluded.step_count,
                    assistant_steps = excluded.assistant_steps,
                    tool_calls = excluded.tool_calls,
                    context_tokens = excluded.context_tokens,
                    context_window = excluded.context_window,
                    watermark_updated_at = excluded.watermark_updated_at,
                    queue_suspended = excluded.queue_suspended,
                    block_reason = excluded.block_reason,
                    waiting_reason = excluded.waiting_reason,
                    summary = excluded.summary,
                    updated_at = excluded.updated_at
                """,
                (
                    rec.session_id,
                    rec.lifecycle_state,
                    rec.turn_seq,
                    rec.abort_epoch,
                    rec.step_count,
                    rec.assistant_steps,
                    rec.tool_calls,
                    rec.context_tokens,
                    rec.context_window,
                    rec.watermark_updated_at,
                    1 if rec.queue_suspended else 0,
                    rec.block_reason,
                    rec.waiting_reason,
                    rec.summary,
                    now_ts,
                ),
            )
        else:
            conn.execute(
                """
                INSERT OR IGNORE INTO sessions(
                    session_id, agent_kernel_id, origin, is_worker, cwd,
                    employee_id, transcript_uri, prompt_head, clone_depth,
                    created_at, extra_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    rec.session_id,
                    rec.agent_kernel,
                    rec.origin,
                    1 if rec.is_worker else 0,
                    rec.cwd,
                    rec.employee_id,
                    rec.transcript_uri,
                    rec.prompt_head,
                    rec.clone_depth,
                    created_ts,
                    extra_json,
                ),
            )
            conn.execute(
                """
                INSERT OR IGNORE INTO session_state(
                    session_id, lifecycle_state, turn_seq, abort_epoch,
                    step_count, assistant_steps, tool_calls, context_tokens,
                    context_window, watermark_updated_at,
                    queue_suspended, block_reason, waiting_reason,
                    summary, updated_at, state_extra_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '{}')
                """,
                (
                    rec.session_id,
                    rec.lifecycle_state,
                    rec.turn_seq,
                    rec.abort_epoch,
                    rec.step_count,
                    rec.assistant_steps,
                    rec.tool_calls,
                    rec.context_tokens,
                    rec.context_window,
                    rec.watermark_updated_at,
                    1 if rec.queue_suspended else 0,
                    rec.block_reason,
                    rec.waiting_reason,
                    rec.summary,
                    now_ts,
                ),
            )

        if rec.relation_kind in LEGACY_RELATION_KINDS:
            anchor_str = _serialize_anchor(rec.extra.get("anchor"))
            note_val = rec.extra.get("note")
            closed_at_val = rec.extra.get("closed_at")
            closed_by_val = rec.extra.get("closed_by")
            is_closed = 1 if closed_at_val is not None else 0
            rel_updated = (
                int(rec.extra["parent_updated_at"])
                if isinstance(rec.extra.get("parent_updated_at"), int | float)
                and rec.extra["parent_updated_at"] > 0
                else now_ts
            )
            if overwrite:
                conn.execute(
                    """
                    INSERT INTO session_relations(
                        child_session_id, parent_session_id, relation_kind,
                        anchor_id, note, closed, closed_at, closed_by,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(child_session_id) DO UPDATE SET
                        parent_session_id = excluded.parent_session_id,
                        relation_kind = excluded.relation_kind,
                        anchor_id = excluded.anchor_id,
                        note = excluded.note,
                        closed = excluded.closed,
                        closed_at = excluded.closed_at,
                        closed_by = excluded.closed_by,
                        updated_at = excluded.updated_at
                    """,
                    (
                        rec.session_id,
                        rec.parent_session_id,
                        rec.relation_kind,
                        anchor_str,
                        str(note_val) if note_val is not None else None,
                        is_closed,
                        int(closed_at_val) if closed_at_val is not None else None,
                        str(closed_by_val) if closed_by_val is not None else None,
                        created_ts,
                        rel_updated,
                    ),
                )
            else:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO session_relations(
                        child_session_id, parent_session_id, relation_kind,
                        anchor_id, note, closed, closed_at, closed_by,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        rec.session_id,
                        rec.parent_session_id,
                        rec.relation_kind,
                        anchor_str,
                        str(note_val) if note_val is not None else None,
                        is_closed,
                        int(closed_at_val) if closed_at_val is not None else None,
                        str(closed_by_val) if closed_by_val is not None else None,
                        created_ts,
                        rel_updated,
                    ),
                )
        elif overwrite:
            conn.execute(
                "DELETE FROM session_relations WHERE child_session_id = ?",
                (rec.session_id,),
            )

    def _get_unlocked(self, conn: sqlite3.Connection, session_id: str) -> SessionOntologyRecord | None:
        row = conn.execute(
            _SELECT_FULL_RECORD_SQL + " WHERE s.session_id = ?",
            (session_id,),
        ).fetchone()
        return _row_to_record(row) if row is not None else None

    def _would_create_parent_cycle_unlocked(
        self,
        conn: sqlite3.Connection,
        child_id: str,
        candidate_parent_id: str,
    ) -> bool:
        """Check whether attaching `child_id` under `candidate_parent_id` creates a cycle."""
        if not child_id or not candidate_parent_id:
            return False
        if candidate_parent_id == child_id:
            return True
        cur: str | None = candidate_parent_id
        visited: set[str] = {child_id}
        for _ in range(64):
            if not cur:
                return False
            if cur in visited:
                return True
            visited.add(cur)
            row = conn.execute(
                "SELECT parent_session_id FROM session_relations WHERE child_session_id = ?",
                (cur,),
            ).fetchone()
            cur = str(row[0]) if row is not None and row[0] else None
        return False

    def _has_any_backing_file(self) -> bool:
        """Return True iff the SQLite db or any historical JSON migration source exists on disk."""
        if self.db_path.is_file():
            return True
        for candidate in (
            self.legacy_store_path,
            lkg_path_for(self.legacy_store_path) if self.legacy_store_path else None,
            self.legacy_ledger_path,
            lkg_path_for(self.legacy_ledger_path) if self.legacy_ledger_path else None,
        ):
            if candidate is not None and candidate.is_file():
                return True
        return False

    # ── Read APIs (lock-free concurrent SQLite WAL reads; zero disk writes on empty dir) ─

    def data_version(self) -> tuple[int | None, int, int]:
        """Return monotonic `(db_ino, external_write_gen, local_write_gen)` for cheap cache invalidation."""
        if not self._has_any_backing_file():
            with self._write_gen_lock:
                ext_gen = self._external_write_gen
                gen = self._local_write_gen
            return (None, ext_gen, gen)
        with self._borrow_entry() as entry:
            row = entry.conn.execute("PRAGMA data_version").fetchone()
            dv = int(row[0]) if row is not None else 0
            db_sig = self._file_sig(self.db_path)
            wal_sig = self._file_sig(Path(f"{self.db_path}-wal"))
            ino = db_sig[2] if db_sig is not None else None
            disk_sig = (db_sig, wal_sig)
            with self._write_gen_lock:
                if dv != entry.last_seen_dv:
                    entry.last_seen_dv = dv
                    self._external_write_gen += 1
                elif (
                    self._last_disk_sig is not None
                    and disk_sig != self._last_disk_sig
                ):
                    self._external_write_gen += 1
                self._last_disk_sig = disk_sig
                ext_gen = self._external_write_gen
                gen = self._local_write_gen
        return (ino, ext_gen, gen)

    def relations_version(self) -> tuple[int | None, int]:
        """Return `(db_ino, relations_version)` via O(1) PK lookup on `store_meta`.

        Unlike ``data_version()``, this monotonic watermark is immune to high-frequency
        ``~R`` ``session_state`` updates (e.g. ``increment_step``, lifecycle transitions)
        and advances ONLY when ``session_relations`` or rigid session origin/worker
        attributes change, across both local and external processes.
        """
        if not self._has_any_backing_file():
            return (None, 0)
        with self._borrow_conn() as conn:
            row = conn.execute(
                "SELECT value FROM store_meta WHERE key = ?",
                (_RELATIONS_VERSION_META_KEY,),
            ).fetchone()
            ver = int(row[0]) if row is not None else 0
            sig = self._file_sig(self.db_path)
            ino = sig[2] if sig is not None else None
        return (ino, ver)

    def get(self, session_id: str) -> SessionOntologyRecord | None:
        """Fetch a session record by session_id."""
        clean_id = str(session_id or "").strip()
        if not clean_id or not self._has_any_backing_file():
            return None
        with self._borrow_conn() as conn:
            return self._get_unlocked(conn, clean_id)

    def list_all(self) -> list[SessionOntologyRecord]:
        """List all active session ontology records ordered by updated_at desc."""
        if not self._has_any_backing_file():
            return []
        with self._borrow_conn() as conn:
            rows = conn.execute(
                _SELECT_FULL_RECORD_SQL + " ORDER BY st.updated_at DESC"
            ).fetchall()
        return [_row_to_record(r) for r in rows]

    def list_schedule_ids(self) -> frozenset[str]:
        """Return all non-worker `origin='schedule'` session IDs via SQL index (zero `list_all()` copy)."""
        if not self._has_any_backing_file():
            return frozenset()
        with self._borrow_conn() as conn:
            rows = conn.execute(
                "SELECT session_id FROM sessions WHERE origin = 'schedule' AND is_worker = 0"
            ).fetchall()
        return frozenset(str(r[0]) for r in rows if r[0])

    def list_running_session_ids(self) -> frozenset[str]:
        """Return all session IDs currently in `lifecycle_state='running'` via `idx_state_lifecycle` index."""
        if not self._has_any_backing_file():
            return frozenset()
        with self._borrow_conn() as conn:
            rows = conn.execute(
                "SELECT session_id FROM session_state WHERE lifecycle_state = 'running'"
            ).fetchall()
        return frozenset(str(r[0]) for r in rows if r[0])

    def get_relation(self, child_id: str) -> dict[str, Any] | None:
        """Fetch the first-class relation entry for `child_id` in O(1) via primary key."""
        clean_id = str(child_id or "").strip()
        if not clean_id or not self._has_any_backing_file():
            return None
        with self._borrow_conn() as conn:
            row = conn.execute(
                _SELECT_RELATION_SQL + " WHERE r.child_session_id = ?",
                (clean_id,),
            ).fetchone()
        return _relation_row_to_dict(row) if row is not None else None

    def list_relations(
        self,
        *,
        parent_id: str | None = None,
        relation_kind: str | None = None,
        include_closed: bool = True,
    ) -> list[dict[str, Any]]:
        """Query first-class session relations via SQL indexes without scanning unrelated sessions."""
        if not self._has_any_backing_file():
            return []
        clauses: list[str] = []
        params: list[Any] = []
        if parent_id is not None:
            clauses.append("r.parent_session_id = ?")
            params.append(str(parent_id).strip())
        if relation_kind is not None:
            clauses.append("r.relation_kind = ?")
            params.append(str(relation_kind).strip())
        if not include_closed:
            clauses.append("r.closed = 0")
        sql = _SELECT_RELATION_SQL
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY r.created_at ASC, r.rowid ASC"
        with self._borrow_conn() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [_relation_row_to_dict(r) for r in rows]

    def list_children(
        self,
        parent_id: str,
        *,
        relation_kind: str | None = None,
        include_closed: bool = True,
    ) -> list[dict[str, Any]]:
        """List direct child relations attached to `parent_id` via `idx_rel_parent`."""
        return self.list_relations(
            parent_id=parent_id,
            relation_kind=relation_kind,
            include_closed=include_closed,
        )

    def count_by_lifecycle_state(self) -> dict[str, int]:
        """Return session counts grouped by `lifecycle_state` via SQL index aggregation."""
        if not self._has_any_backing_file():
            return {}
        with self._borrow_conn() as conn:
            rows = conn.execute(
                "SELECT lifecycle_state, COUNT(*) FROM session_state GROUP BY lifecycle_state"
            ).fetchall()
        return {str(r[0]): int(r[1]) for r in rows}

    # ── Write APIs (atomic BEGIN IMMEDIATE single-row / batch transactions) ─

    def save(self, record: SessionOntologyRecord) -> bool:
        """Upsert a session record atomically."""
        if not record.session_id:
            return False
        with self._borrow_conn() as conn, self._write_tx(conn):
            existing = self._get_unlocked(conn, record.session_id)
            if existing is not None:
                if record.turn_seq < existing.turn_seq:
                    record.turn_seq = existing.turn_seq
                if record.abort_epoch < existing.abort_epoch:
                    record.abort_epoch = existing.abort_epoch
                if not record.employee_id and existing.employee_id:
                    record.employee_id = existing.employee_id
                if record.watermark_updated_at is None and existing.watermark_updated_at is not None:
                    record.assistant_steps = existing.assistant_steps
                    record.tool_calls = existing.tool_calls
                    record.context_tokens = existing.context_tokens
                    record.context_window = existing.context_window
                    record.watermark_updated_at = existing.watermark_updated_at
            record.updated_at = int(time.time())
            affects_rel = self._record_affects_relations_version(existing, record)
            self._upsert_full_record_unlocked(conn, record, overwrite=True)
            if affects_rel:
                self._bump_relations_version_unlocked(conn)
        return True

    def upsert_relation(self, record: SessionOntologyRecord) -> bool:
        """Insert a relation record or incrementally merge lineage fields without clobbering lifecycle_state."""
        if not record.session_id:
            return False
        with self._borrow_conn() as conn, self._write_tx(conn):
            existing = self._get_unlocked(conn, record.session_id)
            if existing is None:
                if record.parent_session_id and (
                    record.parent_session_id == record.session_id
                    or self._would_create_parent_cycle_unlocked(
                        conn, record.session_id, record.parent_session_id
                    )
                ):
                    record.parent_session_id = None
                record.updated_at = int(time.time())
                self._upsert_full_record_unlocked(conn, record, overwrite=True)
                self._bump_relations_version_unlocked(conn)
                return True

            changed = False
            candidate_parent = str(record.parent_session_id or "").strip() or None
            if (
                candidate_parent
                and candidate_parent != existing.session_id
                and not self._would_create_parent_cycle_unlocked(
                    conn, existing.session_id, candidate_parent
                )
            ):
                if not existing.parent_session_id:
                    existing.parent_session_id = candidate_parent
                    existing.extra["parent_updated_at"] = int(time.time())
                    changed = True
                elif (
                    record.relation_kind == "dispatch"
                    and existing.relation_kind in (None, "dispatch")
                    and candidate_parent != existing.parent_session_id
                ):
                    now_ts = int(time.time())
                    _record_dispatch_parent_history(existing.extra, existing.parent_session_id)
                    existing.parent_session_id = candidate_parent
                    existing.extra["parent_updated_at"] = now_ts
                    existing.updated_at = now_ts
                    changed = True

            if record.relation_kind and not existing.relation_kind:
                existing.relation_kind = record.relation_kind
                changed = True
            elif (
                record.relation_kind == "dispatch"
                and existing.relation_kind not in ("dispatch", "branch", "handoff", "clone")
            ):
                existing.relation_kind = "dispatch"
                changed = True

            if record.relation_kind == "clone":
                target_depth = max(1, int(record.clone_depth or 1), int(existing.clone_depth or 0))
                if existing.relation_kind != "clone":
                    existing.relation_kind = "clone"
                    changed = True
                if existing.clone_depth != target_depth:
                    existing.clone_depth = target_depth
                    changed = True
                if existing.is_worker:
                    existing.is_worker = False
                    changed = True
                if existing.origin == "worker":
                    existing.origin = "terminal"
                    changed = True
                if record.extra.get("label") and not existing.extra.get("label"):
                    existing.extra["label"] = record.extra["label"]
                    changed = True
            elif record.is_worker or record.relation_kind == "dispatch":
                if not existing.is_worker:
                    existing.is_worker = True
                    changed = True
                if existing.origin != "worker":
                    existing.origin = "worker"
                    changed = True

            if record.cwd and not existing.cwd:
                existing.cwd = record.cwd
                changed = True
            if record.prompt_head and not existing.prompt_head:
                existing.prompt_head = record.prompt_head
                changed = True
            if record.agent_kernel and not existing.agent_kernel:
                existing.agent_kernel = record.agent_kernel
                changed = True
            if record.employee_id and not existing.employee_id:
                existing.employee_id = record.employee_id
                changed = True
            if record.relation_kind == "branch" and record.extra:
                for key in ("anchor", "note", "closed_at", "closed_by"):
                    if (
                        key in record.extra
                        and record.extra[key] is not None
                        and (key not in existing.extra or existing.extra[key] is None)
                    ):
                        existing.extra[key] = record.extra[key]
                        changed = True

            if not changed:
                return True
            existing.updated_at = max(int(existing.updated_at or 0), int(time.time()))
            self._upsert_full_record_unlocked(conn, existing, overwrite=True)
            self._bump_relations_version_unlocked(conn)
            return True

    def start_turn(
        self,
        session_id: str,
        *,
        summary: str | None = None,
    ) -> SessionOntologyRecord | None:
        """Atomically increment monotonic ``turn_seq`` and mark session ``running``."""
        clean_id = str(session_id or "").strip()
        if not clean_id:
            return None
        with self._borrow_conn() as conn, self._write_tx(conn):
            rec = self._get_unlocked(conn, clean_id)
            if rec is None:
                return None
            rec.turn_seq = max(0, int(rec.turn_seq)) + 1
            was_error = rec.lifecycle_state == "error"
            rec.lifecycle_state = "running"
            rec.waiting_reason = None
            rec.updated_at = int(time.time())
            if summary is not None:
                rec.summary = str(summary)
            elif was_error:
                rec.summary = ""
            conn.execute(
                """
                UPDATE session_state
                SET turn_seq = ?, lifecycle_state = ?, waiting_reason = ?, summary = ?, updated_at = ?
                WHERE session_id = ?
                """,
                (rec.turn_seq, rec.lifecycle_state, rec.waiting_reason, rec.summary, rec.updated_at, clean_id),
            )
            return rec

    def bump_abort_epoch(self, session_id: str) -> SessionOntologyRecord | None:
        """Atomically increment monotonic ``abort_epoch`` when a session is explicitly stopped/aborted."""
        clean_id = str(session_id or "").strip()
        if not clean_id:
            return None
        with self._borrow_conn() as conn, self._write_tx(conn):
            rec = self._get_unlocked(conn, clean_id)
            if rec is None:
                return None
            rec.abort_epoch = max(0, int(rec.abort_epoch)) + 1
            rec.updated_at = int(time.time())
            conn.execute(
                "UPDATE session_state SET abort_epoch = ?, updated_at = ? WHERE session_id = ?",
                (rec.abort_epoch, rec.updated_at, clean_id),
            )
            return rec

    def set_queue_suspended(
        self,
        session_id: str,
        suspended: bool,
        *,
        block_reason: str | None = None,
    ) -> SessionOntologyRecord | None:
        """Atomically update ``queue_suspended`` and ``block_reason`` on a session record."""
        clean_id = str(session_id or "").strip()
        if not clean_id:
            return None
        with self._borrow_conn() as conn, self._write_tx(conn):
            rec = self._get_unlocked(conn, clean_id)
            if rec is None:
                return None
            rec.queue_suspended = bool(suspended)
            rec.block_reason = str(block_reason).strip() or None if block_reason else None
            rec.updated_at = int(time.time())
            conn.execute(
                """
                UPDATE session_state
                SET queue_suspended = ?, block_reason = ?, updated_at = ?
                WHERE session_id = ?
                """,
                (1 if rec.queue_suspended else 0, rec.block_reason, rec.updated_at, clean_id),
            )
            return rec

    def begin_interrupt_and_suspend(
        self,
        session_id: str,
        *,
        reason: str = "interrupt_and_restart_send",
        expected_prior_epoch: int | None = None,
    ) -> SessionOntologyRecord | None:
        """Atomically fence queue injection, bump ``abort_epoch``, and mark ``cancelled`` before interrupt."""
        clean_id = str(session_id or "").strip()
        if not clean_id:
            return None
        with self._borrow_conn() as conn, self._write_tx(conn):
            rec = self._get_unlocked(conn, clean_id)
            if rec is None:
                return None
            if (
                expected_prior_epoch is not None
                and int(rec.abort_epoch) != int(expected_prior_epoch)
            ):
                raise StaleAbortEpochError(
                    f"Abort epoch mismatch for '{clean_id}': expected {expected_prior_epoch}, actual {rec.abort_epoch}"
                )
            rec.abort_epoch = max(0, int(rec.abort_epoch)) + 1
            rec.lifecycle_state = "cancelled"
            rec.queue_suspended = True
            rec.block_reason = "queue_suspended"
            rec.waiting_reason = None
            rec.summary = str(reason or "interrupt_and_restart_send")
            rec.updated_at = int(time.time())
            conn.execute(
                """
                UPDATE session_state
                SET abort_epoch = ?, lifecycle_state = ?, queue_suspended = 1,
                    block_reason = ?, waiting_reason = NULL, summary = ?, updated_at = ?
                WHERE session_id = ?
                """,
                (
                    rec.abort_epoch,
                    rec.lifecycle_state,
                    rec.block_reason,
                    rec.summary,
                    rec.updated_at,
                    clean_id,
                ),
            )
            return rec

    def commit_interrupt_resumed(
        self,
        session_id: str,
        *,
        expected_abort_epoch: int | None = None,
        summary: str | None = None,
    ) -> SessionOntologyRecord | None:
        """Atomically transition an interrupted session back to ``running``, lift suspension, and bump ``turn_seq``."""
        clean_id = str(session_id or "").strip()
        if not clean_id:
            return None
        with self._borrow_conn() as conn, self._write_tx(conn):
            rec = self._get_unlocked(conn, clean_id)
            if rec is None:
                return None
            if (
                expected_abort_epoch is not None
                and int(rec.abort_epoch) != int(expected_abort_epoch)
            ):
                raise StaleAbortEpochError(
                    f"Abort epoch mismatch on resume for '{clean_id}': expected {expected_abort_epoch}, actual {rec.abort_epoch}"
                )
            rec.turn_seq = max(0, int(rec.turn_seq)) + 1
            rec.lifecycle_state = "running"
            rec.queue_suspended = False
            rec.block_reason = None
            rec.waiting_reason = None
            rec.summary = str(summary) if summary is not None else ""
            rec.updated_at = int(time.time())
            conn.execute(
                """
                UPDATE session_state
                SET turn_seq = ?, lifecycle_state = ?, queue_suspended = 0,
                    block_reason = NULL, waiting_reason = NULL, summary = ?, updated_at = ?
                WHERE session_id = ?
                """,
                (rec.turn_seq, rec.lifecycle_state, rec.summary, rec.updated_at, clean_id),
            )
            return rec

    def rollback_interrupt_suspend(
        self,
        session_id: str,
        *,
        block_reason: str | None = None,
        restore_lifecycle_state: str | None = None,
        waiting_reason: str | None = None,
        summary: str | None = None,
    ) -> SessionOntologyRecord | None:
        """Lift ``queue_suspended`` after a pre-disturbance failure while preserving monotonic ``abort_epoch``."""
        clean_id = str(session_id or "").strip()
        if not clean_id:
            return None
        with self._borrow_conn() as conn, self._write_tx(conn):
            rec = self._get_unlocked(conn, clean_id)
            if rec is None:
                return None
            rec.queue_suspended = False
            rec.block_reason = str(block_reason).strip() or None if block_reason else None
            if restore_lifecycle_state is not None:
                rec.lifecycle_state = normalize_session_lifecycle_state(restore_lifecycle_state)
            if waiting_reason is not None or restore_lifecycle_state is not None:
                rec.waiting_reason = waiting_reason
            if summary is not None:
                rec.summary = str(summary)
            rec.updated_at = int(time.time())
            conn.execute(
                """
                UPDATE session_state
                SET queue_suspended = 0, block_reason = ?, lifecycle_state = ?,
                    waiting_reason = ?, summary = ?, updated_at = ?
                WHERE session_id = ?
                """,
                (
                    rec.block_reason,
                    rec.lifecycle_state,
                    rec.waiting_reason,
                    rec.summary,
                    rec.updated_at,
                    clean_id,
                ),
            )
            return rec

    def update_lifecycle_state(
        self,
        session_id: str,
        new_state: str,
        *,
        waiting_reason: str | None = None,
        summary: str | None = None,
        expected_turn_seq: int | None = None,
    ) -> SessionOntologyRecord | None:
        """Update the lifecycle state of an existing session record."""
        clean_id = str(session_id or "").strip()
        if not clean_id:
            return None
        pruned_emp: str | None = None
        should_prune = False
        with self._borrow_conn() as conn, self._write_tx(conn):
            rec = self._get_unlocked(conn, clean_id)
            if rec is None:
                return None
            if expected_turn_seq is not None and int(expected_turn_seq) < int(rec.turn_seq):
                raise StaleTurnSeqError(
                    f"Late turn event rejected for '{clean_id}': "
                    f"event turn_seq={expected_turn_seq} < current turn_seq={rec.turn_seq}"
                )
            normalized = normalize_session_lifecycle_state(new_state)
            if normalized == "cancelled" and rec.lifecycle_state != "cancelled":
                rec.abort_epoch = max(0, int(rec.abort_epoch)) + 1
            rec.lifecycle_state = normalized
            rec.updated_at = int(time.time())
            if waiting_reason is not None:
                rec.waiting_reason = str(waiting_reason)
            elif normalized in {"running", "completed", "error", "cancelled"}:
                rec.waiting_reason = None
            if summary is not None:
                rec.summary = str(summary)
            conn.execute(
                """
                UPDATE session_state
                SET abort_epoch = ?, lifecycle_state = ?, waiting_reason = ?, summary = ?, updated_at = ?
                WHERE session_id = ?
                """,
                (
                    rec.abort_epoch,
                    rec.lifecycle_state,
                    rec.waiting_reason,
                    rec.summary,
                    rec.updated_at,
                    clean_id,
                ),
            )
            pruned_emp = rec.employee_id
            should_prune = normalized in {"completed", "error", "cancelled"}
        if should_prune:
            _notify_terminal_session_hooks([(clean_id, pruned_emp)])
        return rec

    def batch_reconcile_states(
        self,
        updates: list[tuple[Any, ...]],
    ) -> int:
        """Apply multiple `(session_id, target_state, summary[, waiting_reason])` reconciliations atomically."""
        if not updates:
            return 0
        terminal_to_prune: list[tuple[str, str | None]] = []
        changed = 0
        with self._borrow_conn() as conn, self._write_tx(conn):
            now_ts = int(time.time())
            for item in updates:
                raw_sid = item[0]
                raw_state = item[1]
                raw_summary = item[2] if len(item) > 2 else None
                raw_waiting_reason = item[3] if len(item) > 3 else None
                clean_id = str(raw_sid or "").strip()
                if not clean_id:
                    continue
                rec = self._get_unlocked(conn, clean_id)
                if rec is None:
                    continue
                target = normalize_session_lifecycle_state(raw_state)
                if rec.lifecycle_state == "cancelled" and target != "cancelled":
                    continue
                if (
                    rec.lifecycle_state == target
                    and (raw_summary is None or rec.summary == raw_summary)
                    and (
                        raw_waiting_reason is None
                        or rec.waiting_reason == raw_waiting_reason
                    )
                ):
                    continue
                was_error = rec.lifecycle_state == "error"
                rec.lifecycle_state = target
                rec.updated_at = now_ts
                if raw_summary is not None:
                    rec.summary = str(raw_summary)
                elif was_error and target == "running":
                    rec.summary = ""
                if raw_waiting_reason is not None:
                    rec.waiting_reason = str(raw_waiting_reason)
                elif target != "awaiting_input":
                    rec.waiting_reason = None
                conn.execute(
                    """
                    UPDATE session_state
                    SET lifecycle_state = ?, waiting_reason = ?, summary = ?, updated_at = ?
                    WHERE session_id = ?
                    """,
                    (rec.lifecycle_state, rec.waiting_reason, rec.summary, rec.updated_at, clean_id),
                )
                changed += 1
                if target in {"completed", "error", "cancelled"}:
                    terminal_to_prune.append((clean_id, rec.employee_id))
        if terminal_to_prune:
            _notify_terminal_session_hooks(terminal_to_prune)
        return changed

    def reconcile_dispatch_parents(
        self,
        parent_updates: Mapping[str, str],
    ) -> int:
        """Batch-reconcile latest caller attribution for dispatch workers (preserving history, cycle-safe)."""
        if not parent_updates:
            return 0
        changed = 0
        with self._borrow_conn() as conn, self._write_tx(conn):
            now_ts = int(time.time())
            for raw_child, raw_parent in parent_updates.items():
                child_id = str(raw_child or "").strip()
                new_parent = str(raw_parent or "").strip()
                if not child_id or not new_parent or child_id == new_parent:
                    continue
                rec = self._get_unlocked(conn, child_id)
                if rec is None:
                    continue
                if rec.relation_kind in ("branch", "handoff"):
                    continue
                if not rec.is_worker and rec.relation_kind != "dispatch":
                    continue
                if rec.parent_session_id == new_parent:
                    continue
                if self._would_create_parent_cycle_unlocked(conn, child_id, new_parent):
                    continue
                if rec.parent_session_id:
                    _record_dispatch_parent_history(rec.extra, rec.parent_session_id)
                rec.parent_session_id = new_parent
                rec.extra["parent_updated_at"] = now_ts
                if not rec.relation_kind:
                    rec.relation_kind = "dispatch"
                rec.updated_at = max(int(rec.updated_at or 0), now_ts)
                self._upsert_full_record_unlocked(conn, rec, overwrite=True)
                changed += 1
            if changed > 0:
                self._bump_relations_version_unlocked(conn)
        return changed

    def increment_step(self, session_id: str) -> int:
        """Atomically increment step_count for a session, returning new step_count."""
        clean_id = str(session_id or "").strip()
        if not clean_id:
            return 0
        with self._borrow_conn() as conn, self._write_tx(conn):
            row = conn.execute(
                "SELECT step_count FROM session_state WHERE session_id = ?",
                (clean_id,),
            ).fetchone()
            if row is None:
                return 0
            new_count = int(row[0] or 0) + 1
            conn.execute(
                "UPDATE session_state SET step_count = ?, updated_at = ? WHERE session_id = ?",
                (new_count, int(time.time()), clean_id),
            )
            return new_count

    def close_branch(
        self,
        session_id: str,
        *,
        closed_at: int,
        closed_by: str,
        parent_session_id: str | None = None,
    ) -> SessionOntologyRecord | None:
        """Idempotently mark a branch session relation as closed inside SQLite single-database."""
        clean_id = str(session_id or "").strip()
        if not clean_id:
            return None
        with self._borrow_conn() as conn, self._write_tx(conn):
            rec = self._get_unlocked(conn, clean_id)
            if rec is None:
                return None
            if parent_session_id is not None and (
                rec.relation_kind != "branch" or rec.parent_session_id != parent_session_id
            ):
                return None
            if rec.extra.get("closed_at") is not None:
                return rec
            rec.extra["closed_at"] = int(closed_at)
            rec.extra["closed_by"] = str(closed_by)
            rec.updated_at = int(time.time())
            conn.execute(
                """
                UPDATE session_relations
                SET closed = 1, closed_at = ?, closed_by = ?, updated_at = ?
                WHERE child_session_id = ?
                """,
                (int(closed_at), str(closed_by), rec.updated_at, clean_id),
            )
            conn.execute(
                "UPDATE session_state SET updated_at = ? WHERE session_id = ?",
                (rec.updated_at, clean_id),
            )
            self._bump_relations_version_unlocked(conn)
            return rec

    def schema_version(self) -> str:
        """Return the persisted SQLite schema version string."""
        with self._borrow_conn() as conn:
            row = conn.execute(
                "SELECT value FROM store_meta WHERE key = 'schema_version'"
            ).fetchone()
        return str(row[0]) if row is not None else "0"

    def backfill_channel_conversations(self, *, bindings_root: Path | None = None) -> int:
        """Explicitly run idempotent G1 channel conversation backfill (strictly respects isolation guard)."""
        root = Path(bindings_root) if bindings_root is not None else self._resolve_bindings_root_for_backfill()
        with self._borrow_conn() as conn, self._write_tx(conn):
            return self._backfill_channel_conversations_unlocked(conn, bindings_root=root)

    def get_channel_conversation(self, conv_key: str) -> dict[str, Any] | None:
        """Fetch a `channel_conversations` row by `conv_key`."""
        clean_key = str(conv_key or "").strip()
        if not clean_key or not self._has_any_backing_file():
            return None
        with self._borrow_conn() as conn:
            row = conn.execute(
                "SELECT * FROM channel_conversations WHERE conv_key = ?",
                (clean_key,),
            ).fetchone()
        return dict(row) if row is not None else None

    def list_channel_conversations(self) -> list[dict[str, Any]]:
        """List all persisted `channel_conversations` rows ordered by `updated_at DESC`."""
        if not self._has_any_backing_file():
            return []
        with self._borrow_conn() as conn:
            rows = conn.execute(
                "SELECT * FROM channel_conversations ORDER BY updated_at DESC, conv_key ASC"
            ).fetchall()
        return [dict(r) for r in rows]

    def list_channel_conversations_updated_since(self, since_ts: int) -> list[dict[str, Any]]:
        """List persisted `channel_conversations` rows with `updated_at > since_ts` via index."""
        if not self._has_any_backing_file():
            return []
        with self._borrow_conn() as conn:
            rows = conn.execute(
                """
                SELECT * FROM channel_conversations
                WHERE updated_at > ?
                ORDER BY updated_at ASC, conv_key ASC
                """,
                (int(since_ts),),
            ).fetchall()
        return [dict(r) for r in rows]

    def find_channel_conversation_by_active_session(self, session_id: str) -> dict[str, Any] | None:
        """Find the active `channel_conversations` row bound to `session_id` (indexed)."""
        clean_sid = str(session_id or "").strip()
        if not clean_sid or not self._has_any_backing_file():
            return None
        with self._borrow_conn() as conn:
            row = conn.execute(
                """
                SELECT * FROM channel_conversations
                WHERE active_session_id = ?
                ORDER BY updated_at DESC
                LIMIT 1
                """,
                (clean_sid,),
            ).fetchone()
            if row is not None:
                return dict(row)
            gen = conn.execute(
                """
                SELECT conv_key FROM channel_conversation_generations
                WHERE session_id = ?
                ORDER BY generation DESC
                LIMIT 1
                """,
                (clean_sid,),
            ).fetchone()
            if gen is None:
                return None
            conv_row = conn.execute(
                "SELECT * FROM channel_conversations WHERE conv_key = ?",
                (str(gen["conv_key"]),),
            ).fetchone()
            return dict(conv_row) if conv_row is not None else None

    def get_channel_conversation_generations(self, conv_key: str) -> list[dict[str, Any]]:
        """List ordered generation rows for a `conv_key` (`generation ASC`)."""
        clean_key = str(conv_key or "").strip()
        if not clean_key or not self._has_any_backing_file():
            return []
        with self._borrow_conn() as conn:
            rows = conn.execute(
                """
                SELECT * FROM channel_conversation_generations
                WHERE conv_key = ?
                ORDER BY generation ASC
                """,
                (clean_key,),
            ).fetchall()
        return [dict(r) for r in rows]

    def list_channel_generation_rows_by_session(self) -> dict[str, dict[str, Any]]:
        """Batch-read all `channel_conversation_generations` rows keyed by `session_id` (zero N+1)."""
        if not self._has_any_backing_file():
            return {}
        with self._borrow_conn() as conn:
            rows = conn.execute(
                """
                SELECT
                    conv_key,
                    generation,
                    slot_key,
                    session_id,
                    agent_kernel,
                    rollover_reason,
                    carry_handoff_context,
                    superseded_by,
                    handoff_id,
                    created_at,
                    retired_at
                FROM channel_conversation_generations
                WHERE session_id IS NOT NULL AND session_id != ''
                ORDER BY generation DESC, created_at DESC
                """
            ).fetchall()
        out: dict[str, dict[str, Any]] = {}
        for row in rows:
            sid = str(row["session_id"] or "").strip()
            if sid and sid not in out:
                out[sid] = dict(row)
        return out

    def upsert_channel_conversation(self, record: Mapping[str, Any]) -> bool:
        """Atomically upsert a `channel_conversations` row (including 3 nullable `inflight_progress_*` slots)."""
        conv_key = str(record.get("conv_key") or "").strip()
        channel_id = str(record.get("channel_id") or "").strip()
        if not conv_key or not channel_id:
            return False
        state = str(record.get("state") or "active").strip() or "active"
        if state not in _CHANNEL_CONV_STATES:
            raise ValueError(
                f"Invalid channel conversation state {state!r}; expected one of {sorted(_CHANNEL_CONV_STATES)}"
            )
        active_generation = max(1, _opt_non_neg_int(record.get("active_generation"), 1))
        slot_key = str(record.get("slot_key") or conv_key).strip()
        if not slot_key:
            return False
        now_ts = int(time.time())
        created_at = _parse_timestamp_int(record.get("created_at"), now_ts)
        updated_at = _parse_timestamp_int(record.get("updated_at"), now_ts)

        with self._borrow_conn() as conn, self._write_tx(conn):
            conn.execute(
                """
                INSERT INTO channel_conversations(
                    conv_key, channel_id, chat_id, chat_type, thread_id,
                    state, active_session_id, active_generation, slot_key,
                    rollover_reason, binding_fingerprint,
                    last_delivered_session_id, last_delivered_turn_marker,
                    last_user_activity_at,
                    inflight_progress_msg_id, inflight_progress_turn_marker,
                    inflight_progress_updated_at,
                    outbound_channel, outbound_reply_context_json, outbound_employee_id,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(conv_key) DO UPDATE SET
                    channel_id = excluded.channel_id,
                    chat_id = excluded.chat_id,
                    chat_type = excluded.chat_type,
                    thread_id = excluded.thread_id,
                    state = excluded.state,
                    active_session_id = excluded.active_session_id,
                    active_generation = excluded.active_generation,
                    slot_key = excluded.slot_key,
                    rollover_reason = excluded.rollover_reason,
                    binding_fingerprint = excluded.binding_fingerprint,
                    last_delivered_session_id = excluded.last_delivered_session_id,
                    last_delivered_turn_marker = excluded.last_delivered_turn_marker,
                    last_user_activity_at = excluded.last_user_activity_at,
                    inflight_progress_msg_id = excluded.inflight_progress_msg_id,
                    inflight_progress_turn_marker = excluded.inflight_progress_turn_marker,
                    inflight_progress_updated_at = excluded.inflight_progress_updated_at,
                    outbound_channel = COALESCE(excluded.outbound_channel, channel_conversations.outbound_channel),
                    outbound_reply_context_json = COALESCE(excluded.outbound_reply_context_json, channel_conversations.outbound_reply_context_json),
                    outbound_employee_id = COALESCE(excluded.outbound_employee_id, channel_conversations.outbound_employee_id),
                    updated_at = excluded.updated_at
                """,
                (
                    conv_key,
                    channel_id,
                    str(record.get("chat_id") or "").strip(),
                    str(record.get("chat_type") or "").strip(),
                    _opt_nullable_str(record.get("thread_id")),
                    state,
                    _opt_nullable_str(record.get("active_session_id")),
                    active_generation,
                    slot_key,
                    _opt_nullable_str(record.get("rollover_reason")),
                    _opt_nullable_str(record.get("binding_fingerprint")),
                    _opt_nullable_str(record.get("last_delivered_session_id")),
                    _opt_nullable_str(record.get("last_delivered_turn_marker")),
                    _opt_nullable_int(record.get("last_user_activity_at")),
                    _opt_nullable_str(record.get("inflight_progress_msg_id")),
                    _opt_nullable_str(record.get("inflight_progress_turn_marker")),
                    _opt_nullable_int(record.get("inflight_progress_updated_at")),
                    _opt_nullable_str(record.get("outbound_channel")),
                    _opt_nullable_str(record.get("outbound_reply_context_json")),
                    _opt_nullable_str(record.get("outbound_employee_id")),
                    created_at,
                    updated_at,
                ),
            )
        return True

    def update_session_watermark(
        self,
        session_id: str,
        *,
        assistant_steps: int,
        tool_calls: int,
        context_tokens: int,
        context_window: int | None,
        watermark_updated_at: int | None = None,
        step_count: int | None = None,
    ) -> SessionOntologyRecord | None:
        """Atomically persist probed context watermark counters into `session_state`."""
        clean_id = str(session_id or "").strip()
        if not clean_id:
            return None
        ts = int(time.time()) if watermark_updated_at is None else int(watermark_updated_at)
        win_val = (
            int(context_window)
            if isinstance(context_window, int) and not isinstance(context_window, bool) and context_window > 0
            else None
        )
        with self._borrow_conn() as conn, self._write_tx(conn):
            rec = self._get_unlocked(conn, clean_id)
            if rec is None:
                return None
            rec.assistant_steps = max(0, int(assistant_steps))
            rec.tool_calls = max(0, int(tool_calls))
            rec.context_tokens = max(0, int(context_tokens))
            rec.context_window = win_val
            rec.watermark_updated_at = ts
            if step_count is not None:
                rec.step_count = max(0, int(step_count))
            rec.updated_at = max(int(rec.updated_at or 0), ts)
            conn.execute(
                """
                UPDATE session_state
                SET assistant_steps = ?, tool_calls = ?, context_tokens = ?,
                    context_window = ?, watermark_updated_at = ?, step_count = ?,
                    updated_at = ?
                WHERE session_id = ?
                """,
                (
                    rec.assistant_steps,
                    rec.tool_calls,
                    rec.context_tokens,
                    rec.context_window,
                    rec.watermark_updated_at,
                    rec.step_count,
                    rec.updated_at,
                    clean_id,
                ),
            )
            return rec

    # ── HostResourcePressureState (~R) & Resource Admission Queue ────────────

    def upsert_host_resource_pressure_state(
        self,
        *,
        machine_id: str = "local",
        pressure_state: str,
        self_memory_bytes: int,
        total_memory_bytes: int,
        self_memory_ratio: float,
        external_driven_bytes: int = 0,
        host_free_ratio: float = 1.0,
        host_swap_used_ratio: float = 0.0,
        host_pressure_warning: bool = False,
        host_pressure_critical: bool = False,
        l0_concurrency_limit: int = 3,
        cft_browser_bytes: int = 0,
        memory_trending_down: bool = False,
        breakdown: Mapping[str, Any] | None = None,
        updated_at_ms: int | None = None,
    ) -> None:
        """Atomically persist `HostResourcePressureState` (~R) attached to `MachineRuntimeConfig`."""
        mid = str(machine_id or "local").strip() or "local"
        ts_ms = int(time.time() * 1000) if updated_at_ms is None else int(updated_at_ms)
        bd_json = json.dumps(dict(breakdown or {}), ensure_ascii=False, separators=(",", ":"))
        with self._borrow_conn() as conn, self._write_tx(conn):
            conn.execute(
                """
                INSERT INTO host_resource_pressure_state (
                    machine_id, pressure_state, self_memory_bytes, total_memory_bytes,
                    self_memory_ratio, external_driven_bytes, host_free_ratio,
                    host_swap_used_ratio, host_pressure_warning, host_pressure_critical,
                    l0_concurrency_limit, cft_browser_bytes, memory_trending_down,
                    breakdown_json, updated_at_ms
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(machine_id) DO UPDATE SET
                    pressure_state = excluded.pressure_state,
                    self_memory_bytes = excluded.self_memory_bytes,
                    total_memory_bytes = excluded.total_memory_bytes,
                    self_memory_ratio = excluded.self_memory_ratio,
                    external_driven_bytes = excluded.external_driven_bytes,
                    host_free_ratio = excluded.host_free_ratio,
                    host_swap_used_ratio = excluded.host_swap_used_ratio,
                    host_pressure_warning = excluded.host_pressure_warning,
                    host_pressure_critical = excluded.host_pressure_critical,
                    l0_concurrency_limit = excluded.l0_concurrency_limit,
                    cft_browser_bytes = excluded.cft_browser_bytes,
                    memory_trending_down = excluded.memory_trending_down,
                    breakdown_json = excluded.breakdown_json,
                    updated_at_ms = excluded.updated_at_ms
                """,
                (
                    mid,
                    str(pressure_state),
                    max(0, int(self_memory_bytes)),
                    max(0, int(total_memory_bytes)),
                    float(self_memory_ratio),
                    max(0, int(external_driven_bytes)),
                    float(host_free_ratio),
                    float(host_swap_used_ratio),
                    1 if host_pressure_warning else 0,
                    1 if host_pressure_critical else 0,
                    max(1, int(l0_concurrency_limit)),
                    max(0, int(cft_browser_bytes)),
                    1 if memory_trending_down else 0,
                    bd_json,
                    ts_ms,
                ),
            )

    def get_host_resource_pressure_state(
        self,
        *,
        machine_id: str = "local",
    ) -> dict[str, Any] | None:
        """Read current `HostResourcePressureState` (~R) from ontology store."""
        mid = str(machine_id or "local").strip() or "local"
        with self._borrow_conn() as conn:
            row = conn.execute(
                """
                SELECT
                    machine_id, pressure_state, self_memory_bytes, total_memory_bytes,
                    self_memory_ratio, external_driven_bytes, host_free_ratio,
                    host_swap_used_ratio, host_pressure_warning, host_pressure_critical,
                    l0_concurrency_limit, cft_browser_bytes, memory_trending_down,
                    breakdown_json, updated_at_ms
                FROM host_resource_pressure_state
                WHERE machine_id = ?
                """,
                (mid,),
            ).fetchone()
        if row is None:
            return None
        breakdown: dict[str, Any] = {}
        with contextlib.suppress(Exception):
            parsed = json.loads(str(row["breakdown_json"] or "{}"))
            if isinstance(parsed, dict):
                breakdown = parsed
        return {
            "machine_id": str(row["machine_id"]),
            "pressure_state": str(row["pressure_state"]),
            "self_memory_bytes": int(row["self_memory_bytes"]),
            "total_memory_bytes": int(row["total_memory_bytes"]),
            "self_memory_ratio": float(row["self_memory_ratio"]),
            "external_driven_bytes": int(row["external_driven_bytes"]),
            "host_free_ratio": float(row["host_free_ratio"]),
            "host_swap_used_ratio": float(row["host_swap_used_ratio"]),
            "host_pressure_warning": bool(row["host_pressure_warning"]),
            "host_pressure_critical": bool(row["host_pressure_critical"]),
            "l0_concurrency_limit": int(row["l0_concurrency_limit"]),
            "cft_browser_bytes": int(row["cft_browser_bytes"]),
            "memory_trending_down": bool(row["memory_trending_down"]),
            "breakdown": breakdown,
            "updated_at_ms": int(row["updated_at_ms"]),
        }

    def enqueue_resource_admission_item(
        self,
        *,
        queue_id: str,
        item_kind: str,
        priority: str,
        payload: Mapping[str, Any],
        dedup_key: str | None = None,
        enqueued_memory_ratio: float = 0.0,
        queue_reason: str = "",
        queued_at_ms: int | None = None,
    ) -> dict[str, Any]:
        """Persist a queued background admission item (auto-deduplicating on `dedup_key` for P4 schedules)."""
        now_ms = int(time.time() * 1000) if queued_at_ms is None else int(queued_at_ms)
        payload_json = json.dumps(dict(payload), ensure_ascii=False, separators=(",", ":"))
        clean_dedup = str(dedup_key or "").strip() or None
        with self._borrow_conn() as conn, self._write_tx(conn):
            if clean_dedup is not None:
                existing = conn.execute(
                    "SELECT queue_id, queued_at_ms FROM resource_admission_queue WHERE dedup_key = ?",
                    (clean_dedup,),
                ).fetchone()
                if existing is not None:
                    eff_qid = str(existing["queue_id"])
                    conn.execute(
                        """
                        UPDATE resource_admission_queue
                        SET item_kind = ?, priority = ?, status = 'queued',
                            payload_json = ?, updated_at_ms = ?,
                            enqueued_memory_ratio = ?, queue_reason = ?
                        WHERE queue_id = ?
                        """,
                        (
                            str(item_kind),
                            str(priority),
                            payload_json,
                            now_ms,
                            float(enqueued_memory_ratio),
                            str(queue_reason),
                            eff_qid,
                        ),
                    )
                    return {
                        "queue_id": eff_qid,
                        "dedup_key": clean_dedup,
                        "dedup_replaced": True,
                        "queued_at_ms": int(existing["queued_at_ms"]),
                        "updated_at_ms": now_ms,
                    }
            conn.execute(
                """
                INSERT OR REPLACE INTO resource_admission_queue (
                    queue_id, dedup_key, item_kind, priority, status,
                    payload_json, queued_at_ms, updated_at_ms,
                    enqueued_memory_ratio, queue_reason
                ) VALUES (?, ?, ?, ?, 'queued', ?, ?, ?, ?, ?)
                """,
                (
                    str(queue_id),
                    clean_dedup,
                    str(item_kind),
                    str(priority),
                    payload_json,
                    now_ms,
                    now_ms,
                    float(enqueued_memory_ratio),
                    str(queue_reason),
                ),
            )
            return {
                "queue_id": str(queue_id),
                "dedup_key": clean_dedup,
                "dedup_replaced": False,
                "queued_at_ms": now_ms,
                "updated_at_ms": now_ms,
            }

    def list_resource_admission_queue(
        self,
        *,
        status: str | None = "queued",
        item_kind: str | None = None,
    ) -> list[dict[str, Any]]:
        """List persistent admission queue entries ordered by priority (`P2 > P3 > P4`) then FIFO."""
        clauses: list[str] = []
        params: list[Any] = []
        if status is not None:
            clauses.append("status = ?")
            params.append(str(status))
        if item_kind is not None:
            clauses.append("item_kind = ?")
            params.append(str(item_kind))
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"""
            SELECT queue_id, dedup_key, item_kind, priority, status,
                   payload_json, queued_at_ms, updated_at_ms,
                   enqueued_memory_ratio, queue_reason
            FROM resource_admission_queue
            {where}
            ORDER BY
                CASE priority WHEN 'P2' THEN 2 WHEN 'P3' THEN 3 ELSE 4 END ASC,
                queued_at_ms ASC,
                queue_id ASC
        """
        with self._borrow_conn() as conn:
            rows = conn.execute(sql, tuple(params)).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            payload: dict[str, Any] = {}
            with contextlib.suppress(Exception):
                parsed = json.loads(str(r["payload_json"] or "{}"))
                if isinstance(parsed, dict):
                    payload = parsed
            out.append(
                {
                    "queue_id": str(r["queue_id"]),
                    "dedup_key": str(r["dedup_key"]) if r["dedup_key"] is not None else None,
                    "item_kind": str(r["item_kind"]),
                    "priority": str(r["priority"]),
                    "status": str(r["status"]),
                    "payload": payload,
                    "queued_at_ms": int(r["queued_at_ms"]),
                    "updated_at_ms": int(r["updated_at_ms"]),
                    "enqueued_memory_ratio": float(r["enqueued_memory_ratio"]),
                    "queue_reason": str(r["queue_reason"] or ""),
                }
            )
        return out

    def remove_resource_admission_item(self, queue_id: str) -> bool:
        clean_id = str(queue_id or "").strip()
        if not clean_id:
            return False
        with self._borrow_conn() as conn, self._write_tx(conn):
            cur = conn.execute(
                "DELETE FROM resource_admission_queue WHERE queue_id = ?",
                (clean_id,),
            )
            return cur.rowcount > 0

    @staticmethod
    def _clone_record(rec: SessionOntologyRecord) -> SessionOntologyRecord:
        return replace(rec, extra=dict(rec.extra))


_DEFAULT_SESSION_STORE: SessionOntologyStore | None = None
_DEFAULT_STORES_LOCK = threading.Lock()
_DEFAULT_STORES_CACHE: dict[tuple[str, str, str], SessionOntologyStore] = {}


def get_default_session_store() -> SessionOntologyStore:
    """Return the process-cached `SessionOntologyStore` for the active resolved DB path.

    Dynamically keys by `(db_path, legacy_store_path, legacy_ledger_path)` so
    environment overrides (`FRAGO_SESSION_DB_PATH`, `FRAGO_SESSION_STORE_PATH`)
    and test fixture path redirections never leak writes to the real user home.
    Also honors legacy test monkeypatching of `_DEFAULT_SESSION_STORE`.
    """
    if _DEFAULT_SESSION_STORE is not None:
        return _DEFAULT_SESSION_STORE
    db_path, legacy_store, legacy_ledger = resolve_session_db_paths()
    key = (str(db_path), str(legacy_store), str(legacy_ledger))
    with _DEFAULT_STORES_LOCK:
        cached = _DEFAULT_STORES_CACHE.get(key)
        if cached is not None:
            return cached
        store = SessionOntologyStore(
            db_path,
            legacy_store_path=legacy_store,
            legacy_ledger_path=legacy_ledger,
        )
        _DEFAULT_STORES_CACHE[key] = store
        return store


def reset_default_session_store_cache() -> None:
    """Close and clear cached default store instances (for tests)."""
    global _DEFAULT_SESSION_STORE
    _DEFAULT_SESSION_STORE = None
    with _DEFAULT_STORES_LOCK:
        stores = list(_DEFAULT_STORES_CACHE.values())
        _DEFAULT_STORES_CACHE.clear()
    for st in stores:
        with contextlib.suppress(Exception):
            st.close()
