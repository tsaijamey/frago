"""Frago 原生非阻塞派发与跨内核会话流回投引擎 (Async Dispatch & Session Callback)。

设计目标：
1. 调用方身份自识别：屏蔽 5 套 CLI Agent（claude / codex / opencode / agy / coreagent）环境变量差异，
   自动识别发起命令的父会话 ID（``caller_session_id``）。
2. 默认秒级非阻塞回执：``frago employee invoke/ask`` 与 Employee 会话发起的 ``frago agent`` / ``frago agent send``
   默认不阻塞当前 CLI 工具调用，秒级返回 ``[dispatched]`` 回执并立即退出 0。
3. 后台独立守护盯梢与多跳屏障：由脱离父进程会话组的后台 watcher 进程执行目标会话回合；
   若目标会话（如同侪员工 B）在回合内又异步派发了下属 Worker，则自动等待子派发收口后再提取最终结论。
4. 跨内核会话流回投：通过 ``workbench_queue`` + ``session_send`` 将结构化回传报文投递回发起方会话流，
   在发起方回合空闲时自动唤醒新回合。
"""

from __future__ import annotations

import contextlib
import copy
import dataclasses
import json
import logging
import os
import re
import stat
import subprocess
import sys
import threading
import time
import uuid
from collections import OrderedDict
from collections.abc import Callable, Iterator, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows fallback
    fcntl = None  # type: ignore[assignment]

from frago.employee.store import frago_home
from frago.env_registry import child_agent_strip_env
from frago.file_guard import FileLockTimeoutError, atomic_write_text, locked_file
from frago.ontology import (
    CALLBACK_LEGITIMATE_WAIT_DISPOSITIONS,
    CALLBACK_ORPHAN_DELIVERING_UNREACHABLE_GRACE_S,
    CALLBACK_ORPHAN_DELIVERING_WATCHER_DEAD_GRACE_S,
    CALLBACK_ORPHAN_MIN_UNREACHABLE_SCANS,
    CALLBACK_ORPHAN_RUNNING_GRACE_S,
    CALLBACK_WAIT_DISPOSITIONS,
    ActionContractError,
    build_adopt_orphan_dispatch_watcher_contract,
    build_claim_callback_inbox_contract,
    build_finalize_dispatch_job_contract,
    build_reap_orphan_dispatch_job_contract,
    build_record_callback_delivery_outcome_contract,
    build_validate_worker_resume_target_boundary_contract,
    compute_callback_wait_disposition,
    ontological_action,
)
from frago.session.boot_ledger import (
    current_server_boot_id,
    get_host_boot_time_epoch,
    has_host_rebooted_since,
    is_in_post_reboot_recovery_window,
)
from frago.session.hot_cache import register_hot_cache
from frago.session.report_offload import (
    current_next_seq,
    extract_latest_substantive_assistant_output,
    extract_task_interval_report,
)
from frago.session.self_id import (
    _resolve_bound_session_id,
    resolve_self,
)

logger = logging.getLogger(__name__)

# 测试钩子：允许单测拦截后台进程拉起与回投动作
_async_spawner_override: Callable[[Path], None] | None = None
_callback_sender_override: Callable[[str, str, str | None], bool] | None = None

CALLBACK_DELIVERY_MAX_ATTEMPTS = 8
CALLBACK_DELIVERY_BACKOFF_SECONDS: tuple[int, ...] = (15, 30, 60, 120, 300, 600, 900, 1800)
RECOVERABLE_FAILED_WINDOW_SECONDS = 24 * 60 * 60
CALLBACK_MAX_REBOOT_SALVAGE_COUNT = 3
DEFAULT_ASYNC_DISPATCH_MAX_WALL_S = 6 * 3600.0
_LIGHTWEIGHT_QUEUE_MAX_TEXT = 100_000


class TargetSessionBusyError(ActionContractError):
    """目标会话正由其他调用方执行中，拒绝跨调用方并发续接或抢占（#161）。"""

    def __init__(
        self,
        target_session_id: str,
        *,
        active_job_id: str,
        active_caller_session_id: str,
        requested_caller_session_id: str,
        message: str | None = None,
    ) -> None:
        self.target_session_id = target_session_id
        self.active_job_id = active_job_id
        self.active_caller_session_id = active_caller_session_id
        self.requested_caller_session_id = requested_caller_session_id
        detail = message or (
            f"目标会话 {target_session_id} 正在被另一调用方（caller={active_caller_session_id}，"
            f"job={active_job_id}）执行中，拒绝由 caller={requested_caller_session_id} 并发续接"
            "（禁止提前递进 turn_seq 以避免 tmux 撞名及丢失运行中回合完成事件）。"
        )
        super().__init__(detail)


def _canonical_target_session_id(target_session_id: str) -> str:
    """将目标会话 ID 归一化为真实绑定会话 ID（若存在认领映射），确保锁键唯一。"""
    clean_sid = str(target_session_id or "").strip()
    if not clean_sid:
        return ""
    with contextlib.suppress(Exception):
        resolved, _ = _resolve_bound_session_id(clean_sid)
        if resolved and resolved.strip():
            return resolved.strip()
    return clean_sid


def _target_dispatch_lock_path(target_session_id: str) -> Path:
    """目标会话跨调用方派发互斥锁路径（与 ``locked_file`` 协同提供进程内+跨进程排他锁）。"""
    canonical = _canonical_target_session_id(target_session_id) or "unknown"
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", canonical)[:120] or "unknown"
    return dispatch_store_dir() / "locks" / f"target-{safe}.lock"


def _find_cross_caller_active_job(
    target_session_id: str,
    *,
    caller_session_id: str,
) -> AsyncDispatchJob | None:
    """检查目标会话当前是否已被其他调用方持有运行中回合（#161）。"""
    clean_sid = str(target_session_id or "").strip()
    if not clean_sid:
        return None
    canonical_sid = _canonical_target_session_id(clean_sid)
    target_ids = {clean_sid, canonical_sid}
    req_caller = str(caller_session_id or "").strip()

    for existing in list_dispatch_jobs(active_only=True, _reconcile=False):
        if existing.status != "running":
            continue
        if getattr(existing, "execution_completed_at", None):
            continue
        if getattr(existing, "superseded_by", None):
            continue
        existing_sid = str(existing.target_session_id or "").strip()
        if not existing_sid:
            continue
        existing_canonical = _canonical_target_session_id(existing_sid)
        if existing_sid not in target_ids and existing_canonical not in target_ids:
            continue
        existing_caller = str(existing.caller_session_id or "").strip()
        if existing_caller == req_caller:
            continue
        watcher_pid = getattr(existing, "watcher_pid", None)
        if isinstance(watcher_pid, int) and watcher_pid > 0 and not _is_pid_alive(watcher_pid):
            continue
        return existing
    return None


def _assert_target_session_available_for_caller(
    target_session_id: str,
    *,
    caller_session_id: str,
) -> None:
    """在递进 ``turn_seq`` 或落盘新派发单前，校验目标会话未被其他调用方并发占用。"""
    conflict = _find_cross_caller_active_job(
        target_session_id,
        caller_session_id=caller_session_id,
    )
    if conflict is not None:
        raise TargetSessionBusyError(
            str(target_session_id or "").strip(),
            active_job_id=conflict.job_id,
            active_caller_session_id=str(conflict.caller_session_id or "").strip(),
            requested_caller_session_id=str(caller_session_id or "").strip(),
        )


def _resolve_effective_dispatch_timeout(job: AsyncDispatchJob) -> float:
    """解析派发单生效的墙钟超时上限（秒）。

    - 调用方显式传入 ``job.timeout > 0`` 时以显式值为准；
    - 否则应用宽松的全局安全网墙钟上限（默认 6h，可通过 ``FRAGO_ASYNC_DISPATCH_MAX_WALL_S`` 覆盖，
      设为 ``<= 0`` 可显式关闭），防止任何驱动完成探针异常导致 watcher 永久空转卡死。
    """
    if job.timeout and job.timeout > 0:
        return float(job.timeout)
    raw = os.environ.get("FRAGO_ASYNC_DISPATCH_MAX_WALL_S", "").strip()
    if raw:
        with contextlib.suppress(ValueError):
            val = float(raw)
            return val if val > 0 else 0.0
    return DEFAULT_ASYNC_DISPATCH_MAX_WALL_S

_LIGHTWEIGHT_FAMILY_DIRS: tuple[str, ...] = (
    "claude",
    "opencode",
    "codex",
    "coreagent",
    "agy",
    "claude-code",
)
_LIGHTWEIGHT_KERNEL_TO_DIR: dict[str, str] = {
    "claude": "claude",
    "claude-code": "claude",
    "opencode": "opencode",
    "codex": "codex",
    "coreagent": "coreagent",
    "agy": "agy",
}
_TRANSIENT_DELIVERY_MARKERS: tuple[str, ...] = (
    "importerror",
    "cannot import name",
    "modulenotfounderror",
    "no module named",
    "connectionrefused",
    "connection refused",
    "econnrefused",
    "broken pipe",
    "reset by peer",
    "timed out",
    "timeout",
    "temporarily",
    "server restart",
    "wait window",
    "not_stopped",
    "busy",
    "retained in queue",
    "transient",
    "patrol",
    "did not accept",
    "not_accepted",
    "did not confirm",
    "unconfirmed",
    "cold start",
    "cold_start",
    "proxy",
    "502",
    "503",
    "504",
    "429",
    "tmux",
    "socket",
    "warming",
    "warmup",
    "reconnecting",
    "circuit breaker tripped (transient",
)


class TransientCallbackDeliveryError(RuntimeError):
    """瞬态回传投递故障（如环境导入失败、服务重启中、会话忙等），应保留排队与退避重试。"""


def _utc_now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_utc_ts(raw: str | None) -> float | None:
    if not raw or not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    try:
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        dt = datetime.fromisoformat(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.timestamp()
    except ValueError:
        return None


CALLBACK_PERMANENT_MAX_ATTEMPTS = 3
CALLBACK_TRANSIENT_MAX_ATTEMPTS = 8
CALLBACK_MAX_RETRY_WINDOW_S = 3600.0
_PERMANENT_CALLBACK_ERROR_RE = re.compile(
    r"(?i)(?:eligibility\s+check\s+failed|not\s+found|unknown\s+session|"
    r"archived|unauthorized|forbidden|invalid\s+session|permanently|\beof\b)"
)


def _is_permanent_callback_error(reason: str | None) -> bool:
    if not reason:
        return False
    # Never classify explicit transient cold-start/tmux/proxy/unconfirmed failures as permanent.
    if _is_transient_delivery_error(None, reason) and not re.search(
        r"(?i)(?:unknown\s+session|invalid\s+session|permanently|archived|unauthorized|forbidden)",
        reason,
    ):
        return False
    return bool(_PERMANENT_CALLBACK_ERROR_RE.search(reason))


def _compute_next_retry_at(attempts: int, *, now_ts: float | None = None) -> str:
    idx = min(max(0, int(attempts)), len(CALLBACK_DELIVERY_BACKOFF_SECONDS) - 1)
    base = float(now_ts) if now_ts is not None else time.time()
    dt = datetime.fromtimestamp(base + CALLBACK_DELIVERY_BACKOFF_SECONDS[idx], tz=UTC)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _is_transient_delivery_error(
    exc: BaseException | None = None,
    error_text: str | None = None,
) -> bool:
    if exc is not None:
        if isinstance(
            exc,
            (
                ImportError,
                ModuleNotFoundError,
                TransientCallbackDeliveryError,
                ConnectionError,
                TimeoutError,
                OSError,
            ),
        ):
            return True
        if isinstance(exc, (TypeError, ValueError, KeyError, AttributeError)):
            return False
    combined = " ".join(
        part for part in (str(exc) if exc is not None else "", error_text or "") if part
    ).lower()
    if not combined:
        return False
    return any(marker in combined for marker in _TRANSIENT_DELIVERY_MARKERS)


def _lightweight_sessions_root() -> Path:
    custom = os.environ.get("FRAGO_SESSION_DIR", "").strip()
    if custom:
        return Path(custom).expanduser()
    return frago_home() / "sessions"


def _lightweight_queue_dir(session_id: str) -> Path:
    """仅用标准库定位会话队列目录，严禁导入 ``workbench_queue`` / ``decision_inbox`` 等重依赖。"""
    root = _lightweight_sessions_root()
    clean_sid = str(session_id or "").strip()
    for fam_dir in _LIGHTWEIGHT_FAMILY_DIRS:
        candidate = root / fam_dir / clean_sid
        if candidate.is_dir():
            return candidate
    if clean_sid.startswith("core_"):
        return root / "coreagent" / clean_sid
    if clean_sid.startswith("ses_"):
        return root / "opencode" / clean_sid
    custom_db = os.environ.get("FRAGO_SESSION_DB_PATH", "").strip()
    custom_store = os.environ.get("FRAGO_SESSION_STORE_PATH", "").strip()
    db_candidates: list[Path] = []
    json_candidates: list[Path] = []
    if custom_db:
        db_candidates.append(Path(custom_db).expanduser())
    if custom_store:
        sp = Path(custom_store).expanduser()
        if sp.suffix.lower() == ".json":
            json_candidates.append(sp)
            db_candidates.append(
                sp.with_name("session-ontology.db")
                if sp.name == "session-ontology-store.json"
                else sp.with_suffix(".db")
            )
        else:
            db_candidates.append(sp)
    if not db_candidates:
        db_candidates.append(frago_home() / "workbench" / "session-ontology.db")
    if not json_candidates:
        json_candidates.append(frago_home() / "workbench" / "session-ontology-store.json")

    for db_path in db_candidates:
        if not db_path.is_file():
            continue
        with contextlib.suppress(Exception):
            import sqlite3

            conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=1.0)
            try:
                row = conn.execute(
                    "SELECT agent_kernel_id FROM sessions WHERE session_id = ?",
                    (clean_sid,),
                ).fetchone()
            finally:
                conn.close()
            if row and row[0]:
                kernel = str(row[0]).strip().lower()
                mapped = _LIGHTWEIGHT_KERNEL_TO_DIR.get(kernel)
                if mapped:
                    return root / mapped / clean_sid

    for store_path in json_candidates:
        if not store_path.is_file():
            continue
        with contextlib.suppress(Exception):
            raw = json.loads(store_path.read_text(encoding="utf-8"))
            sessions = raw.get("sessions") if isinstance(raw, dict) else None
            rec: dict[str, Any] | None = None
            if isinstance(sessions, dict):
                val = sessions.get(clean_sid)
                if isinstance(val, dict):
                    rec = val
            elif isinstance(sessions, list):
                for item in sessions:
                    if isinstance(item, dict) and str(item.get("session_id") or "").strip() == clean_sid:
                        rec = item
                        break
            if rec is not None:
                kernel = str(rec.get("agent_kernel") or "").strip().lower()
                mapped = _LIGHTWEIGHT_KERNEL_TO_DIR.get(kernel)
                if mapped:
                    return root / mapped / clean_sid
    return root / "claude" / clean_sid


@contextlib.contextmanager
def _lightweight_flock(lock_path: Path) -> Iterator[None]:
    with _flock_path(lock_path):
        yield


def _lightweight_register_active_queue(session_id: str) -> None:
    clean_sid = str(session_id or "").strip()
    if not clean_sid:
        return
    root = _lightweight_sessions_root()
    root.mkdir(parents=True, exist_ok=True)
    index_path = root / "active-workbench-queues.json"
    with locked_file(index_path, timeout_s=10.0, exclusive=True):
        sids: set[str] = set()
        seeded = False
        if index_path.is_file():
            with contextlib.suppress(Exception):
                raw = json.loads(index_path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    sids = set(raw.get("session_ids") or [])
                    seeded = bool(raw.get("seeded", False))
                elif isinstance(raw, list):
                    sids = set(raw)
        if clean_sid not in sids:
            sids.add(clean_sid)
            tmp = index_path.with_name(
                f"active-workbench-queues.json.tmp{os.getpid()}.{uuid.uuid4().hex[:6]}"
            )
            payload = {
                "version": 1,
                "session_ids": sorted(sids),
                "seeded": seeded,
                "updated_at_ms": int(time.time() * 1000),
            }
            tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
            os.replace(tmp, index_path)


def _lightweight_read_queue_receipt(session_id: str) -> dict[str, Any]:
    directory = _lightweight_queue_dir(session_id)
    state_path = directory / "workbench-queue-state.json"
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _lightweight_has_queued_job(session_id: str, job_id: str) -> bool:
    if not session_id or not job_id:
        return False
    directory = _lightweight_queue_dir(session_id)
    q_path = directory / "workbench-queue.json"
    try:
        data = json.loads(q_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(data, dict) or not isinstance(data.get("items"), list):
        return False
    return any(isinstance(it, dict) and it.get("job_id") == job_id for it in data["items"])


def _lightweight_enqueue_callback_with_status(
    session_id: str,
    *,
    prompt: str,
    job_id: str | None,
    cwd: str | None = None,
) -> tuple[str | None, bool, bool]:
    """零重依赖幂等落盘入队：返回 ``(item_id, already_delivered, newly_enqueued)``。"""
    clean_sid = str(session_id or "").strip()
    if not clean_sid or not str(prompt or "").strip():
        return None, False, False
    directory = _lightweight_queue_dir(clean_sid)
    directory.mkdir(parents=True, exist_ok=True)
    with locked_file(directory / "workbench-queue.json", timeout_s=10.0, exclusive=True):
        state_path = directory / "workbench-queue-state.json"
        if job_id and state_path.is_file():
            with contextlib.suppress(Exception):
                st = json.loads(state_path.read_text(encoding="utf-8"))
                if isinstance(st, dict) and job_id in (st.get("delivered_job_ids") or []):
                    return None, True, False

        q_path = directory / "workbench-queue.json"
        items: list[dict[str, Any]] = []
        if q_path.is_file():
            with contextlib.suppress(Exception):
                raw = json.loads(q_path.read_text(encoding="utf-8"))
                if isinstance(raw, dict) and isinstance(raw.get("items"), list):
                    items = [it for it in raw["items"] if isinstance(it, dict)]

        if job_id:
            for existing in items:
                if existing.get("job_id") == job_id:
                    _lightweight_register_active_queue(clean_sid)
                    return str(existing.get("id") or "") or None, False, False

        now_ms = int(time.time() * 1000)
        item_id = f"q-{now_ms}-{uuid.uuid4().hex[:6]}"
        safe_text = prompt.strip()[:_LIGHTWEIGHT_QUEUE_MAX_TEXT]
        items.append(
            {
                "id": item_id,
                "text": safe_text,
                "skills": [],
                "image_paths": [],
                "doc_paths": [],
                "attachments": 0,
                "prompt": prompt,
                "cwd": cwd,
                "job_id": job_id,
                "created_at": now_ms,
            }
        )
        tmp = q_path.with_name(f"workbench-queue.json.tmp{os.getpid()}.{uuid.uuid4().hex[:6]}")
        tmp.write_text(
            json.dumps({"version": 1, "items": items}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        os.replace(tmp, q_path)
    _lightweight_register_active_queue(clean_sid)
    return item_id, False, True


def _lightweight_enqueue_callback(
    session_id: str,
    *,
    prompt: str,
    job_id: str | None,
    cwd: str | None = None,
) -> tuple[str | None, bool]:
    """零重依赖幂等落盘入队：返回 ``(item_id, already_delivered)``。"""
    item_id, already_delivered, _newly = _lightweight_enqueue_callback_with_status(
        session_id,
        prompt=prompt,
        job_id=job_id,
        cwd=cwd,
    )
    return item_id, already_delivered


def _lightweight_local_server_port() -> int | None:
    if os.environ.get("FRAGO_ASYNC_DISPATCH_NO_SERVER") == "1":
        return None
    if "PYTEST_CURRENT_TEST" in os.environ and os.environ.get("FRAGO_ASYNC_DISPATCH_ALLOW_SERVER") != "1":
        return None
    try:
        from frago.server.daemon import get_server_port, is_server_running

        running, _pid = is_server_running()
        if running:
            return get_server_port()
    except Exception:
        return None
    return None


def dispatch_store_dir_readonly() -> Path:
    """只读返回异步派发任务账本目录路径（绝不创建目录）。"""
    return frago_home() / "sessions" / "async_dispatches"


def dispatch_store_dir() -> Path:
    """异步派发任务账本目录：``~/.frago/sessions/async_dispatches``。"""
    d = dispatch_store_dir_readonly()
    d.mkdir(parents=True, exist_ok=True)
    return d


def dispatch_logs_dir() -> Path:
    """异步派发 watcher 日志目录：``~/.frago/logs/async_dispatches``。"""
    d = frago_home() / "logs" / "async_dispatches"
    d.mkdir(parents=True, exist_ok=True)
    return d


@dataclasses.dataclass
class AsyncDispatchJob:
    """单次异步派发任务记录。"""

    job_id: str
    kind: str  # "employee" | "worker" | "drive_send" | "clone"
    mode: str  # "invoke" | "ask" | "new" | "resume" | "send" | "clone" | "clone_resume"
    caller_session_id: str
    caller_employee_id: str | None
    caller_cwd: str | None
    target_session_id: str
    target_name: str | None
    employee_id: str | None
    agent: str
    cwd: str
    prompt: str
    task_summary: str
    resume: str | None = None
    model: str | None = None
    profile_id: str | None = None
    timeout: int | None = None
    env_list: list[str] = dataclasses.field(default_factory=list)
    clone_depth: int = 0
    clone_label: str | None = None
    launch_handle: str | None = None
    claimed_at: str | None = None
    session_jump_ready: bool | None = None
    profile_name: str | None = None
    model_source: str = "unknown"  # "explicit" | "profile_default" | "role_default" | "harness_default" | "unknown"
    prompt_source: str = "inline"  # "inline" | "file"
    prompt_file: str | None = None
    user_prompt: str | None = None
    expects_callback: bool = True
    caller_tool_call_id: str | None = None
    watcher_started_at: float | None = None
    cancelled_at: str | None = None
    cancel_reason: str | None = None
    status: str = "pending"  # "pending" | "running" | "delivering" | "completed" | "failed" | "superseded" | "cancelled"
    turn_seq: int = 0
    abort_epoch: int = 0
    supersede_key: str | None = None
    superseded_by: str | None = None
    watcher_pid: int | None = None
    exit_code: int = 0
    output: str = ""
    error: str = ""
    report_file: str | None = None
    report_total_chars: int | None = None
    report_truncated: bool = False
    delivery_state: str = "queued"  # "queued" | "delivering" | "delivered" | "failed"
    delivery_channel: str | None = None  # "idle_batch" | "hook_piggyback"
    delivery_attempts: int = 0
    delivery_error: str | None = None
    worker_finished_at: str | None = None
    delivery_failure_kind: str | None = None  # "transient" | "permanent" | None
    next_retry_at: str | None = None
    execution_completed_at: str | None = None
    delivered_at: str | None = None
    created_at: str = dataclasses.field(default_factory=_utc_now)
    updated_at: str = dataclasses.field(default_factory=_utc_now)
    completed_at: str | None = None
    wait_disposition: str | None = None
    first_eligible_at: str | None = None
    unreachable_since: str | None = None
    unreachable_scan_count: int = 0
    failure_kind: str | None = None
    reaped_at: str | None = None
    reap_reason: str | None = None
    reap_trigger: str | None = None
    prior_job_status: str | None = None
    prior_delivery_state: str | None = None
    prior_wait_disposition: str | None = None
    elapsed_since_update_s: float | None = None
    grace_s: float | None = None
    blocked_reason: str | None = None
    blocked_hint: str | None = None
    caller_audience: str | None = None
    caller_conv_key: str | None = None
    caller_channel: str | None = None
    caller_channel_instance: str | None = None
    caller_tenant_trust_tier: str | None = None
    caller_session_origin: str | None = None
    redirected_from: str | None = None
    active_retry_window_started_at: str | None = None
    last_attempt_host_boot_epoch: float | None = None
    reboot_salvage_count: int = 0
    watcher_ownership: str = "watcher_owned"  # "watcher_owned" | "server_adopted" | "orphan_reaped"
    owner_boot_id: str | None = None
    adopted_at: str | None = None
    admission_priority: str | None = None
    queued_at: str | None = None
    dequeued_at: str | None = None
    started_at: float | None = None
    queue_reason: str | None = None
    enqueued_memory_ratio: float | None = None
    queue_position: int | None = None
    watcher_mode: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> AsyncDispatchJob:
        fields = {f.name for f in dataclasses.fields(cls)}
        filtered = {k: v for k, v in data.items() if k in fields}
        if "delivery_state" not in filtered and "status" in data:
            st = str(data.get("status") or "").strip().lower()
            if st == "completed":
                filtered["delivery_state"] = "delivered"
            elif st in {"failed", "superseded", "cancelled"}:
                filtered["delivery_state"] = "failed"
            elif st in {"pending", "running", "delivering"}:
                filtered["delivery_state"] = "queued"
        if "launch_handle" not in filtered and filtered.get("target_session_id"):
            filtered["launch_handle"] = filtered["target_session_id"]
        if "expects_callback" not in filtered:
            filtered["expects_callback"] = True
        if "prompt_source" not in filtered:
            filtered["prompt_source"] = "file" if filtered.get("prompt_file") else "inline"
        if "model_source" not in filtered:
            filtered["model_source"] = "unknown"
        if not filtered.get("watcher_ownership"):
            filtered["watcher_ownership"] = (
                "orphan_reaped" if filtered.get("reaped_at") else "watcher_owned"
            )
        return cls(**filtered)


_DISPATCH_INDEX_MAX_BUCKETS = 16
_DISPATCH_INDEX_LOCK = threading.RLock()


def _scan_dispatch_snapshot(root: Path) -> list[tuple[Path, AsyncDispatchJob]]:
    """兼容 top3 调用方的快照扫描适配，底层复用增量派发桶。"""
    return [(root / f"{j.job_id}.json", _clone_dispatch_job(j)) for j in _refresh_dispatch_bucket(root)]


def _parse_dispatch_ts(raw_ts: Any, fallback_mtime: float = 0.0) -> int:
    """将派发单的 ISO-8601 时间字符串或数值解析为 epoch 秒。"""
    if isinstance(raw_ts, int | float) and raw_ts > 0:
        return int(raw_ts)
    if isinstance(raw_ts, str) and raw_ts.strip():
        text = raw_ts.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        with contextlib.suppress(ValueError):
            return int(datetime.fromisoformat(text).timestamp())
    return int(fallback_mtime) if fallback_mtime > 0 else 0


def latest_dispatch_parents_by_target(
    dispatch_dir: Path | None = None,
) -> dict[str, tuple[str, int]]:
    """从权威异步派发账本反查每条 worker 的最新调用方归属（复用内存增量快照桶，零全盘重读）。

    返回 ``{target_session_id: (latest_caller_session_id, created_at_epoch)}``。
    按派发创建时刻 ``created_at``（同秒时按 ``turn_seq``、``job_id`` 递增）取最新一条，
    绝不创建目录，也不修改任何磁盘文件。
    """
    target_dir = (
        dispatch_dir
        if dispatch_dir is not None
        else (frago_home() / "sessions" / "async_dispatches")
    )
    if not target_dir.is_dir():
        return {}
    _refresh_dispatch_bucket(target_dir)
    key = os.path.abspath(target_dir)
    with _DISPATCH_INDEX_LOCK:
        bucket = _DISPATCH_INDEX_BUCKETS.get(key)
        if bucket is None:
            return {}
        if (
            bucket.target_parents is not None
            and bucket.target_parents_rev == bucket.entries_rev
        ):
            return dict(bucket.target_parents)
        entries_snapshot = list(bucket.entries.items())
        snap_rev = bucket.entries_rev

    best: dict[str, tuple[int, int, str, str]] = {}
    for name, snap in entries_snapshot:
        job = snap.job
        kind = str(job.kind or "").strip().lower()
        if kind not in ("worker", "employee"):
            continue
        caller = str(job.caller_session_id or "").strip()
        if not caller:
            continue
        fallback_mtime = snap.sig[0] / 1e9 if snap.sig[0] > 0 else 0.0
        ts = _parse_dispatch_ts(job.created_at, fallback_mtime=fallback_mtime)
        turn_seq = int(job.turn_seq or 0)
        job_id = str(job.job_id or name[:-5]).strip()
        rank = (ts, turn_seq, job_id)
        for raw_child in (job.target_session_id, job.resume):
            child = str(raw_child or "").strip()
            if not child or child == caller:
                continue
            prev = best.get(child)
            if prev is None or rank >= (prev[0], prev[1], prev[2]):
                best[child] = (ts, turn_seq, job_id, caller)

    result = {child: (item[3], item[0]) for child, item in best.items()}
    with _DISPATCH_INDEX_LOCK:
        live_bucket = _DISPATCH_INDEX_BUCKETS.get(key)
        if live_bucket is not None and live_bucket.entries_rev == snap_rev:
            live_bucket.target_parents = result
            live_bucket.target_parents_rev = snap_rev
    return dict(result)


def _can_write_relation_ledger() -> bool:
    """避免 pytest 在未隔离会话本体单库路径时误写宿主机真实 `~/.frago/workbench/session-ontology.db`。"""
    if not os.environ.get("PYTEST_CURRENT_TEST"):
        return True
    try:
        from frago.session import session_origin
        from frago.session.store import get_default_session_store

        real_default_db = Path.home() / ".frago" / "workbench" / "session-ontology.db"
        real_default_ledger = Path.home() / ".frago" / "workbench" / "agent-launches.json"
        active_db = Path(get_default_session_store().db_path)
        return active_db != real_default_db or Path(session_origin.LAUNCH_LEDGER) != real_default_ledger
    except Exception:
        return False


def _record_dispatch_relation_best_effort(
    *,
    child_session_id: str,
    parent_session_id: str,
    agent_type: str,
    cwd: str,
    prompt_head: str,
) -> None:
    if not child_session_id or not parent_session_id or child_session_id == parent_session_id:
        return
    if not _can_write_relation_ledger():
        return
    with contextlib.suppress(Exception):
        from frago.session.session_origin import record_relation

        record_relation(
            kind="dispatch",
            child_session_id=child_session_id,
            parent_session_id=parent_session_id,
            agent_type=agent_type,
            cwd=cwd,
            prompt_head=prompt_head,
        )


@dataclasses.dataclass(slots=True)
class _DispatchSnapshotEntry:
    sig: tuple[int, int, int]  # (st_mtime_ns, st_size, st_ino)
    job: AsyncDispatchJob
    written_gen: int = 0


@dataclasses.dataclass(slots=True)
class _DispatchDirBucket:
    initialized: bool = False
    entries: dict[str, _DispatchSnapshotEntry] = dataclasses.field(default_factory=dict)
    by_caller: dict[str, set[str]] = dataclasses.field(default_factory=dict)
    active_names: set[str] = dataclasses.field(default_factory=set)
    reconcile_names: set[str] = dataclasses.field(default_factory=set)
    deleted_gen: dict[str, int] = dataclasses.field(default_factory=dict)
    scan_lock: threading.Lock = dataclasses.field(default_factory=threading.Lock)
    dir_mtime_ns: int = 0
    last_full_scan_mono: float = 0.0
    entries_rev: int = 0
    sorted_jobs_rev: int = -1
    sorted_jobs: list[AsyncDispatchJob] | None = None
    target_parents_rev: int = -1
    target_parents: dict[str, tuple[str, int]] | None = None


def _needs_superseded_reconcile(job: AsyncDispatchJob) -> bool:
    return job.status == "superseded" and (
        (getattr(job, "delivery_state", "queued") or "queued") in ("queued", "delivering")
    )


def _rebuild_bucket_by_caller_locked(bucket: _DispatchDirBucket) -> None:
    by_caller: dict[str, set[str]] = {}
    active_names: set[str] = set()
    reconcile_names: set[str] = set()
    for name, entry in bucket.entries.items():
        cid = (entry.job.caller_session_id or "").strip()
        if cid:
            by_caller.setdefault(cid, set()).add(name)
        if entry.job.status in _DISPATCH_ACTIVE_STATUSES:
            active_names.add(name)
            reconcile_names.add(name)
        elif _needs_superseded_reconcile(entry.job):
            reconcile_names.add(name)
    bucket.by_caller = by_caller
    bucket.active_names = active_names
    bucket.reconcile_names = reconcile_names
    bucket.entries_rev += 1
    bucket.sorted_jobs = None
    bucket.target_parents = None


def _update_bucket_entry_locked(
    bucket: _DispatchDirBucket,
    name: str,
    new_entry: _DispatchSnapshotEntry | None,
) -> None:
    old_entry = bucket.entries.get(name)
    if old_entry is not None:
        old_cid = (old_entry.job.caller_session_id or "").strip()
        if old_cid and old_cid in bucket.by_caller:
            bucket.by_caller[old_cid].discard(name)
            if not bucket.by_caller[old_cid]:
                bucket.by_caller.pop(old_cid, None)
        bucket.active_names.discard(name)
        bucket.reconcile_names.discard(name)
    if new_entry is None:
        bucket.entries.pop(name, None)
    else:
        bucket.entries[name] = new_entry
        new_cid = (new_entry.job.caller_session_id or "").strip()
        if new_cid:
            bucket.by_caller.setdefault(new_cid, set()).add(name)
        if new_entry.job.status in _DISPATCH_ACTIVE_STATUSES:
            bucket.active_names.add(name)
            bucket.reconcile_names.add(name)
        elif _needs_superseded_reconcile(new_entry.job):
            bucket.reconcile_names.add(name)
    bucket.entries_rev += 1
    bucket.sorted_jobs = None
    bucket.target_parents = None


def _get_sorted_bucket_jobs_locked(bucket: _DispatchDirBucket) -> list[AsyncDispatchJob]:
    if bucket.sorted_jobs is not None and bucket.sorted_jobs_rev == bucket.entries_rev:
        return list(bucket.sorted_jobs)
    ordered = [bucket.entries[name].job for name in sorted(bucket.entries)]
    bucket.sorted_jobs = ordered
    bucket.sorted_jobs_rev = bucket.entries_rev
    return list(ordered)


_DISPATCH_FAST_PATH_MIN_ENTRIES = 64
_DISPATCH_FULL_SCAN_INTERVAL_S = 120.0
_DISPATCH_ACTIVE_STATUSES = frozenset({"queued", "pending", "running", "delivering"})


_DISPATCH_WRITE_GEN: int = 0
_DISPATCH_INDEX_BUCKETS: OrderedDict[str, _DispatchDirBucket] = OrderedDict()


def _next_dispatch_write_gen_locked() -> int:
    global _DISPATCH_WRITE_GEN
    _DISPATCH_WRITE_GEN += 1
    return _DISPATCH_WRITE_GEN
_DISPATCH_CACHE_STATS: dict[str, int] = {
    "hits": 0,
    "misses": 0,
    "reloads": 0,
    "evictions": 0,
    "write_throughs": 0,
}


def _clone_dispatch_job(job: AsyncDispatchJob) -> AsyncDispatchJob:
    cloned = copy.copy(job)
    cloned.env_list = list(job.env_list)
    return cloned


def _get_dispatch_bucket(root: Path, *, create: bool = True) -> _DispatchDirBucket | None:
    key = os.path.abspath(root)
    bucket = _DISPATCH_INDEX_BUCKETS.get(key)
    if bucket is not None:
        _DISPATCH_INDEX_BUCKETS.move_to_end(key)
        return bucket
    if not create:
        return None
    while len(_DISPATCH_INDEX_BUCKETS) >= _DISPATCH_INDEX_MAX_BUCKETS:
        _DISPATCH_INDEX_BUCKETS.popitem(last=False)
        _DISPATCH_CACHE_STATS["evictions"] += 1
    bucket = _DispatchDirBucket()
    _DISPATCH_INDEX_BUCKETS[key] = bucket
    return bucket


def _read_dispatch_job_file(path: Path) -> AsyncDispatchJob | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return AsyncDispatchJob.from_dict(data)
    except Exception as exc:  # noqa: BLE001
        logger.warning("读取异步派发单文件失败：%s（%s）", path, exc)
        return None
    return None


def _refresh_dispatch_bucket(
    root: Path, *, return_jobs: bool = True
) -> list[AsyncDispatchJob]:
    """进程内纯内存增量快照刷新：按目录单飞扫描 + 全局单调代数 MVCC 合并，既避免并发双扫描旧盖新，又不阻塞单条写通与读取。"""
    key = os.path.abspath(root)
    if not root.is_dir():
        with _DISPATCH_INDEX_LOCK:
            _DISPATCH_INDEX_BUCKETS.pop(key, None)
        return []

    with _DISPATCH_INDEX_LOCK:
        orig_bucket = _get_dispatch_bucket(root, create=True)
        assert orig_bucket is not None

    with orig_bucket.scan_lock:
        try:
            cur_dir_mtime_ns = os.stat(root).st_mtime_ns
        except OSError:
            return []
        now_mono = time.monotonic()
        with _DISPATCH_INDEX_LOCK:
            prev_entries = dict(orig_bucket.entries)
            prev_active_names = list(orig_bucket.active_names)
            scan_gen = _DISPATCH_WRITE_GEN
            can_fast_recheck = (
                orig_bucket.initialized
                and len(prev_entries) >= _DISPATCH_FAST_PATH_MIN_ENTRIES
                and cur_dir_mtime_ns == orig_bucket.dir_mtime_ns
                and (now_mono - orig_bucket.last_full_scan_mono) < _DISPATCH_FULL_SCAN_INTERVAL_S
            )

        if can_fast_recheck:
            # 大目录快速增量路径（0 sidecar 文件）：目录 mtime 未变且在对账窗内，
            # 仅对当前活跃（非终态）任务单做 stat() 校验，避免重复遍历数千个历史终态文件。
            updated_entries: dict[str, _DispatchSnapshotEntry] = {}
            removed_names: set[str] = set()
            fast_hits = max(0, len(prev_entries) - len(prev_active_names))
            fast_reloads = 0
            for name in prev_active_names:
                cached = prev_entries.get(name)
                if cached is None:
                    continue
                fpath = root / name
                try:
                    st = os.stat(fpath)
                except OSError:
                    removed_names.add(name)
                    continue
                sig = (st.st_mtime_ns, st.st_size, st.st_ino)
                if sig == cached.sig:
                    fast_hits += 1
                    continue
                job = _read_dispatch_job_file(fpath)
                if job is None:
                    removed_names.add(name)
                else:
                    updated_entries[name] = _DispatchSnapshotEntry(sig=sig, job=job, written_gen=0)
                    fast_reloads += 1

            with _DISPATCH_INDEX_LOCK:
                _DISPATCH_CACHE_STATS["hits"] += fast_hits
                _DISPATCH_CACHE_STATS["reloads"] += fast_reloads
                if _DISPATCH_INDEX_BUCKETS.get(key) is orig_bucket:
                    for name in removed_names:
                        live = orig_bucket.entries.get(name)
                        if live is None or live.written_gen <= scan_gen:
                            _update_bucket_entry_locked(orig_bucket, name, None)
                    for name, new_entry in updated_entries.items():
                        live = orig_bucket.entries.get(name)
                        if live is None or live.written_gen <= scan_gen:
                            _update_bucket_entry_locked(orig_bucket, name, new_entry)
                    return _get_sorted_bucket_jobs_locked(orig_bucket) if return_jobs else []
                if not return_jobs:
                    return []
                merged = dict(prev_entries)
                for name in removed_names:
                    merged.pop(name, None)
                merged.update(updated_entries)
                return [merged[name].job for name in sorted(merged)]

        new_entries: dict[str, _DispatchSnapshotEntry] = {}
        hits = 0
        reloads = 0
        misses = 0
        try:
            with os.scandir(root) as it:
                for entry in it:
                    name = entry.name
                    if name.startswith(".") or not name.endswith(".json"):
                        continue
                    try:
                        st = entry.stat()
                    except OSError:
                        continue
                    if not stat.S_ISREG(st.st_mode):
                        continue
                    sig = (st.st_mtime_ns, st.st_size, st.st_ino)
                    cached = prev_entries.get(name)
                    if cached is not None and cached.sig == sig:
                        new_entries[name] = cached
                        hits += 1
                        continue
                    job = _read_dispatch_job_file(Path(entry.path))
                    if job is None:
                        continue
                    new_entries[name] = _DispatchSnapshotEntry(sig=sig, job=job, written_gen=0)
                    if cached is not None:
                        reloads += 1
                    else:
                        misses += 1
        except OSError:
            return []

        with _DISPATCH_INDEX_LOCK:
            _DISPATCH_CACHE_STATS["hits"] += hits
            _DISPATCH_CACHE_STATS["reloads"] += reloads
            _DISPATCH_CACHE_STATS["misses"] += misses
            # 若扫描期间发生 clear_dispatch_cache() 或 LRU 淘汰，放弃写回避免旧快照覆盖新桶
            if _DISPATCH_INDEX_BUCKETS.get(key) is not orig_bucket:
                return [new_entries[name].job for name in sorted(new_entries)]
            if scan_gen != _DISPATCH_WRITE_GEN:
                for del_name, del_g in list(orig_bucket.deleted_gen.items()):
                    if del_g > scan_gen:
                        new_entries.pop(del_name, None)
                    else:
                        orig_bucket.deleted_gen.pop(del_name, None)
                for name, live_entry in orig_bucket.entries.items():
                    if live_entry.written_gen > scan_gen:
                        new_entries[name] = live_entry
            elif orig_bucket.deleted_gen:
                orig_bucket.deleted_gen.clear()
            entries_unchanged = (
                orig_bucket.initialized
                and reloads == 0
                and misses == 0
                and len(new_entries) == len(prev_entries)
                and scan_gen == _DISPATCH_WRITE_GEN
            )
            if not entries_unchanged:
                orig_bucket.entries = new_entries
                _rebuild_bucket_by_caller_locked(orig_bucket)
            orig_bucket.initialized = True
            orig_bucket.dir_mtime_ns = cur_dir_mtime_ns
            orig_bucket.last_full_scan_mono = time.monotonic()
            return _get_sorted_bucket_jobs_locked(orig_bucket) if return_jobs else []


def _refresh_dispatch_bucket_for_caller(root: Path, caller_session_id: str) -> list[AsyncDispatchJob]:
    """按发起方会话 ID 从增量快照桶精准读取该会话的派发单（O(caller_jobs)）。"""
    cid = (caller_session_id or "").strip()
    if not cid:
        return []
    _refresh_dispatch_bucket(root)
    key = os.path.abspath(root)
    with _DISPATCH_INDEX_LOCK:
        bucket = _DISPATCH_INDEX_BUCKETS.get(key)
        if bucket is None:
            return []
        names = sorted(bucket.by_caller.get(cid, ()))
        return [
            bucket.entries[name].job
            for name in names
            if name in bucket.entries
        ]


def clear_dispatch_cache() -> int:
    """清空进程内派发任务快照缓存并返回被清理的条目总数。"""
    global _ALL_CALLER_INDEX_MEM_CACHE
    with _DISPATCH_INDEX_LOCK:
        cleared = sum(len(b.entries) for b in _DISPATCH_INDEX_BUCKETS.values())
        _DISPATCH_INDEX_BUCKETS.clear()
        _ALL_CALLER_INDEX_MEM_CACHE = None
        return cleared


def dispatch_cache_stats() -> dict[str, int]:
    """返回派发任务内存快照缓存的只读统计信息。"""
    with _DISPATCH_INDEX_LOCK:
        entries = sum(len(b.entries) for b in _DISPATCH_INDEX_BUCKETS.values())
        return {
            "buckets": len(_DISPATCH_INDEX_BUCKETS),
            "entries": entries,
            "hits": _DISPATCH_CACHE_STATS["hits"],
            "misses": _DISPATCH_CACHE_STATS["misses"],
            "reloads": _DISPATCH_CACHE_STATS["reloads"],
            "evictions": _DISPATCH_CACHE_STATS["evictions"],
            "write_throughs": _DISPATCH_CACHE_STATS["write_throughs"],
        }


def _evict_stale_dispatch_buckets() -> int:
    """清理目录已不存在的缓存桶（供 hot_cache 周期巡检调用）。"""
    with _DISPATCH_INDEX_LOCK:
        stale_keys = [k for k in _DISPATCH_INDEX_BUCKETS if not Path(k).is_dir()]
        evicted = 0
        for key in stale_keys:
            bucket = _DISPATCH_INDEX_BUCKETS.pop(key, None)
            if bucket is not None:
                evicted += len(bucket.entries)
        _DISPATCH_CACHE_STATS["evictions"] += evicted
        return evicted


def inbox_revs_dir_readonly() -> Path:
    """只读返回 CallbackInbox 单调版本号独立目录（与 ``async_dispatches`` 与 ``workbench-queue.json`` 双重物理隔离，绝不向派发账本目录写入 sidecar）。"""
    return dispatch_store_dir_readonly().parent / "callback_inbox_revs"


def _inbox_rev_path(caller_session_id: str, *, readonly: bool = False) -> Path:  # noqa: ARG001
    """返回发起方会话独立的 ``CallbackInbox`` 单调版本号文件路径（与人工队列与派发账本目录双重物理隔离）。"""
    safe_sid = re.sub(r"[^A-Za-z0-9._-]", "_", caller_session_id.strip())
    base = inbox_revs_dir_readonly()
    return base / f"{safe_sid}.rev"


def get_caller_inbox_rev(caller_session_id: str) -> int:
    """只读返回发起方会话 ``CallbackInbox`` 的单调版本号 ``inbox_rev``（未写入过时为 0，绝不写盘）。"""
    clean_cid = str(caller_session_id or "").strip()
    if not clean_cid:
        return 0
    path = _inbox_rev_path(clean_cid, readonly=True)
    try:
        raw = path.read_text(encoding="utf-8").strip()
        return max(0, int(raw))
    except FileNotFoundError:
        return 0
    except (OSError, ValueError) as exc:
        logger.warning("读取发起方 inbox_rev 失败（caller=%s, path=%s）：%s", clean_cid, path, exc)
        return 0


def bump_caller_inbox_rev(caller_session_id: str) -> int:
    """原子递增发起方会话 ``CallbackInbox`` 的单调版本号 ``inbox_rev``。"""
    clean_cid = str(caller_session_id or "").strip()
    if not clean_cid:
        return 0
    path = _inbox_rev_path(clean_cid)
    with _DISPATCH_INDEX_LOCK:
        path.parent.mkdir(parents=True, exist_ok=True)
        cur = get_caller_inbox_rev(clean_cid)
        next_rev = cur + 1
        atomic_write_text(path, f"{next_rev}\n", save_lkg=False)
        return next_rev


def dispatch_revs_dir_readonly() -> Path:
    """只读返回每父会话派遣过程单调版本号 ``dispatch_rev`` 独立目录。"""
    return dispatch_store_dir_readonly().parent / "dispatch_revs"


def _dispatch_rev_path(caller_session_id: str, *, readonly: bool = False) -> Path:  # noqa: ARG001
    safe_sid = re.sub(r"[^A-Za-z0-9._-]", "_", caller_session_id.strip())
    base = dispatch_revs_dir_readonly()
    return base / f"{safe_sid}.rev"


def get_caller_dispatch_rev(caller_session_id: str) -> int:
    """只读返回父会话单调派遣水标 ``dispatch_rev``（未写入过时为 0，绝不写盘）。"""
    clean_cid = str(caller_session_id or "").strip()
    if not clean_cid:
        return 0
    path = _dispatch_rev_path(clean_cid, readonly=True)
    try:
        raw = path.read_text(encoding="utf-8").strip()
        return max(0, int(raw))
    except FileNotFoundError:
        return 0
    except (OSError, ValueError) as exc:
        logger.warning("读取发起方 dispatch_rev 失败（caller=%s, path=%s）：%s", clean_cid, path, exc)
        return 0


def bump_caller_dispatch_rev(caller_session_id: str) -> int:
    """原子递增父会话单调派遣水标 ``dispatch_rev``。"""
    clean_cid = str(caller_session_id or "").strip()
    if not clean_cid:
        return 0
    path = _dispatch_rev_path(clean_cid)
    with _DISPATCH_INDEX_LOCK:
        path.parent.mkdir(parents=True, exist_ok=True)
        cur = get_caller_dispatch_rev(clean_cid)
        next_rev = cur + 1
        atomic_write_text(path, f"{next_rev}\n", save_lkg=False)
        return next_rev


#: 跨进程搬运「落盘被脱敏掉的真凭据」的短命通道名（#183）。
#: 值只经子进程环境（内存）传一次，绝不落盘；被消费后立刻从当前进程环境弹出，不传给孙进程。
DISPATCH_ENV_HANDOFF_ENV = "FRAGO_DISPATCH_ENV_HANDOFF"

#: 主服务事件循环托管路径的内存交接槽（job_id → 真实 env 条目）。进程重启即失效：
#: 宁可让那一单拿不到凭据而失败，也绝不把真凭据写进磁盘。
_ENV_HANDOFF_STASH: dict[str, list[str]] = {}
_ENV_HANDOFF_STASH_MAX = 64


def _redact_env_entries_for_disk(env_list: list[str] | None) -> list[str]:
    """落盘前对 ``env_list`` 逐条做高置信度脱敏（没命中凭据形状的变量原样保留）。"""
    if not env_list:
        return []
    from frago.security.redaction import redact_string

    return [redact_string(str(item)) for item in env_list]


def _secret_env_entries(env_list: list[str] | None) -> list[str]:
    """挑出会被脱敏器改写（即携带高置信凭据）的 ``env_list`` 条目。"""
    if not env_list:
        return []
    from frago.security.redaction import redact_text

    out: list[str] = []
    for item in env_list:
        text = str(item)
        _redacted, hits, _cats = redact_text(text)
        if hits:
            out.append(text)
    return out


def register_dispatch_env_handoff(job_id: str, entries: list[str] | None) -> None:
    """登记某一单的真凭据 env 条目（只驻内存，供同机执行时还原落盘占位）。"""
    clean_id = str(job_id or "").strip()
    clean_entries = [str(e) for e in (entries or []) if isinstance(e, str) and "=" in e]
    if not clean_id or not clean_entries:
        return
    if len(_ENV_HANDOFF_STASH) >= _ENV_HANDOFF_STASH_MAX and clean_id not in _ENV_HANDOFF_STASH:
        for stale in list(_ENV_HANDOFF_STASH)[: len(_ENV_HANDOFF_STASH) - _ENV_HANDOFF_STASH_MAX + 1]:
            _ENV_HANDOFF_STASH.pop(stale, None)
    _ENV_HANDOFF_STASH[clean_id] = clean_entries


def hydrate_dispatch_job_env(job: AsyncDispatchJob) -> int:
    """把任务单里被脱敏成占位的 env 条目还原成真值，返回还原条数。

    还原不到（跨进程交接已失效）就保持占位原样——绝不让占位串冒充凭据混进子进程。
    """
    entries = _ENV_HANDOFF_STASH.pop(str(getattr(job, "job_id", "") or "").strip(), None)
    if not entries or not job.env_list:
        return 0
    real: dict[str, str] = {}
    for item in entries:
        key, sep, value = item.partition("=")
        if sep and key:
            real[key] = value
    restored = 0
    hydrated: list[str] = []
    for item in job.env_list:
        text = str(item)
        key, sep, _value = text.partition("=")
        if sep and "[REDACTED:" in text and key in real:
            hydrated.append(f"{key}={real[key]}")
            restored += 1
            continue
        hydrated.append(text)
    if restored:
        job.env_list = hydrated
    return restored


def save_dispatch_job(job: AsyncDispatchJob) -> Path:
    """持久化异步派发任务单（fsync 原子写盘、更新活跃索引与水标并写通内存快照）。

    ``env_list`` 与失败详情落盘前一律过高置信脱敏（#183）：内存里的 ``job`` 保持真值不清洗，
    同机同进程执行不受影响；真值跨进程只走短命环境通道，不落盘。
    """
    job.updated_at = _utc_now()
    path = dispatch_store_dir() / f"{job.job_id}.json"
    before_dir_mtime_ns: int | None = None
    with contextlib.suppress(OSError):
        before_dir_mtime_ns = os.stat(path.parent).st_mtime_ns
    payload = job.to_dict()
    payload["env_list"] = _redact_env_entries_for_disk(payload.get("env_list"))
    if payload.get("error"):
        from frago.security.redaction import redact_string

        payload["error"] = redact_string(str(payload["error"]))
    atomic_write_text(
        path,
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        save_lkg=False,
    )
    after_dir_mtime_ns: int | None = None
    with contextlib.suppress(OSError):
        after_dir_mtime_ns = os.stat(path.parent).st_mtime_ns
    if (job.caller_session_id or "").strip():
        try:
            bump_caller_inbox_rev(job.caller_session_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "递增发起方 inbox_rev 失败（caller=%s, job=%s）：%s",
                job.caller_session_id,
                job.job_id,
                exc,
            )
        try:
            bump_caller_dispatch_rev(job.caller_session_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "递增发起方 dispatch_rev 失败（caller=%s, job=%s）：%s",
                job.caller_session_id,
                job.job_id,
                exc,
            )
    try:
        st = os.stat(path)
    except OSError:
        st = None
    if st is not None and stat.S_ISREG(st.st_mode):
        sig = (st.st_mtime_ns, st.st_size, st.st_ino)
        with _DISPATCH_INDEX_LOCK:
            bucket = _get_dispatch_bucket(path.parent, create=True)
            assert bucket is not None
            gen = _next_dispatch_write_gen_locked()
            bucket.deleted_gen.pop(path.name, None)
            _update_bucket_entry_locked(
                bucket,
                path.name,
                _DispatchSnapshotEntry(
                    sig=sig,
                    job=_clone_dispatch_job(job),
                    written_gen=gen,
                ),
            )
            if (
                bucket.initialized
                and before_dir_mtime_ns is not None
                and after_dir_mtime_ns is not None
                and bucket.dir_mtime_ns == before_dir_mtime_ns
            ):
                bucket.dir_mtime_ns = after_dir_mtime_ns
            _DISPATCH_CACHE_STATS["write_throughs"] += 1
    try:
        _sync_active_dispatch_index_for_job(job)
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "增量同步活跃派发索引失败（caller=%s, job=%s）：%s",
            job.caller_session_id,
            job.job_id,
            exc,
        )
    return path


def load_dispatch_job(job_id_or_path: str | Path) -> AsyncDispatchJob | None:
    """读取异步派发任务单（命中内存快照且 ``(mtime_ns, size, ino)`` 一致时免读盘）。"""
    path = (
        Path(job_id_or_path)
        if isinstance(job_id_or_path, Path) or str(job_id_or_path).endswith(".json")
        else dispatch_store_dir() / f"{job_id_or_path}.json"
    )
    try:
        st = os.stat(path)
    except OSError:
        if not path.name.startswith(".") and path.name.endswith(".json"):
            with _DISPATCH_INDEX_LOCK:
                bucket = _get_dispatch_bucket(path.parent, create=False)
                if bucket is not None:
                    gen = _next_dispatch_write_gen_locked()
                    _update_bucket_entry_locked(bucket, path.name, None)
                    bucket.deleted_gen[path.name] = gen
        return None
    if not stat.S_ISREG(st.st_mode):
        return None

    cacheable = not path.name.startswith(".") and path.name.endswith(".json")
    sig = (st.st_mtime_ns, st.st_size, st.st_ino)
    read_gen = 0
    if cacheable:
        with _DISPATCH_INDEX_LOCK:
            read_gen = _DISPATCH_WRITE_GEN
            bucket = _get_dispatch_bucket(path.parent, create=False)
            if bucket is not None:
                cached = bucket.entries.get(path.name)
                if cached is not None and cached.sig == sig:
                    _DISPATCH_CACHE_STATS["hits"] += 1
                    return _clone_dispatch_job(cached.job)

    job = _read_dispatch_job_file(path)
    if job is None:
        return None
    if cacheable:
        with _DISPATCH_INDEX_LOCK:
            bucket = _get_dispatch_bucket(path.parent, create=True)
            assert bucket is not None
            existing = bucket.entries.get(path.name)
            newer_write = existing is not None and existing.written_gen > read_gen
            newer_delete = bucket.deleted_gen.get(path.name, 0) > read_gen
            if not newer_write and not newer_delete:
                gen = _next_dispatch_write_gen_locked()
                bucket.deleted_gen.pop(path.name, None)
                _update_bucket_entry_locked(
                    bucket,
                    path.name,
                    _DispatchSnapshotEntry(
                        sig=sig,
                        job=job,
                        written_gen=gen,
                    ),
                )
            if existing is not None:
                _DISPATCH_CACHE_STATS["reloads"] += 1
            else:
                _DISPATCH_CACHE_STATS["misses"] += 1
        return _clone_dispatch_job(job)
    return job


_RECORD_DELIVERY_OUTCOME_CONTRACT = build_record_callback_delivery_outcome_contract()
_FINALIZE_DISPATCH_JOB_CONTRACT = build_finalize_dispatch_job_contract()
_CLAIM_CALLBACK_INBOX_CONTRACT = build_claim_callback_inbox_contract()
_REAP_ORPHAN_DISPATCH_JOB_CONTRACT = build_reap_orphan_dispatch_job_contract()
_ADOPT_ORPHAN_DISPATCH_WATCHER_CONTRACT = build_adopt_orphan_dispatch_watcher_contract()
_VALIDATE_WORKER_RESUME_BOUNDARY_CONTRACT = build_validate_worker_resume_target_boundary_contract()


class EmployeeSessionWorkerResumeForbiddenError(ActionContractError):
    """Pre-submit hard block: generic worker/resume MUST NOT target an employee-owned session."""

    def __init__(
        self,
        *,
        target_session_id: str,
        target_employee_id: str,
        caller_employee_id: str | None = None,
        recommended_command: str,
    ) -> None:
        self.target_session_id = target_session_id
        self.target_employee_id = target_employee_id
        self.caller_employee_id = caller_employee_id
        self.recommended_command = recommended_command
        self.message = (
            f"禁止通过通用 worker 通道（frago agent --resume）续接数字员工会话 {target_session_id}"
            f"（归属岗位：{target_employee_id}）。"
            f"请改用员工专用通道：{recommended_command}"
        )
        super().__init__(self.message)

    def to_json_payload(self) -> dict[str, Any]:
        return {
            "status": "error",
            "error_code": "worker_resume_employee_session_forbidden",
            "target_session_id": self.target_session_id,
            "target_employee_id": self.target_employee_id,
            "caller_employee_id": self.caller_employee_id,
            "recommended_command": self.recommended_command,
            "message": self.message,
        }


def _resolve_target_session_employee_owner(target_session_id: str) -> str | None:
    """Authoritatively resolve whether ``target_session_id`` belongs to a registered employee."""
    clean_sid = str(target_session_id or "").strip()
    if not clean_sid:
        return None
    candidates = [clean_sid]
    canonical = _canonical_target_session_id(clean_sid)
    if canonical and canonical not in candidates:
        candidates.append(canonical)

    # 1. SessionOntologyService authoritative employee_id lookup
    with contextlib.suppress(Exception):
        from frago.session.service import get_default_session_service

        svc = get_default_session_service()
        for sid in candidates:
            rec = svc.get_session(sid)
            if rec is not None:
                emp_id = str(getattr(rec, "employee_id", None) or "").strip()
                if emp_id:
                    return emp_id

    # 2. Employee service / post active_session_ids attribution lookup
    with contextlib.suppress(Exception):
        from frago.employee.service import resolve_session_employee_id

        for sid in candidates:
            emp_id = resolve_session_employee_id(sid)
            if isinstance(emp_id, str) and emp_id.strip():
                return emp_id.strip()
    return None


@ontological_action(_VALIDATE_WORKER_RESUME_BOUNDARY_CONTRACT)
def _enforce_worker_resume_boundary_contract(
    *,
    target_session_id: str,
    target_employee_id: str | None,
    mode: str,
    allow_override: bool,
) -> dict[str, Any]:
    return {
        "target_session_id": target_session_id,
        "target_employee_id": target_employee_id,
        "mode": mode,
        "allowed": True,
    }


def validate_worker_resume_target_boundary(
    target_session_id: str,
    *,
    caller_session_id: str | None = None,
    mode: str = "resume",
) -> dict[str, Any]:
    """Pre-submit boundary guard: block ``worker/resume`` targeting employee-owned sessions."""
    clean_sid = str(target_session_id or "").strip()
    if not clean_sid:
        return {"target_session_id": "", "target_employee_id": None, "mode": mode, "allowed": True}

    block_enabled = os.environ.get("FRAGO_BLOCK_WORKER_RESUME_EMPLOYEE", "1").strip().lower() not in {
        "0",
        "false",
        "no",
        "off",
    }
    target_emp_id = _resolve_target_session_employee_owner(clean_sid)
    if target_emp_id and block_enabled:
        caller_emp_id: str | None = None
        if caller_session_id:
            with contextlib.suppress(Exception):
                _, caller_emp_id = is_employee_caller_session(caller_session_id)
        if caller_emp_id and caller_emp_id == target_emp_id:
            recommended = (
                f'frago employee clone --resume {clean_sid} "你的续接指令"'
            )
        else:
            recommended = (
                f'frago employee invoke {target_emp_id} "参考前序会话 {clean_sid} 产出继续处理：你的跨岗协查指令"'
            )
        try:
            _enforce_worker_resume_boundary_contract(
                target_session_id=clean_sid,
                target_employee_id=target_emp_id,
                mode=mode,
                allow_override=False,
            )
        except ActionContractError as exc:
            raise EmployeeSessionWorkerResumeForbiddenError(
                target_session_id=clean_sid,
                target_employee_id=target_emp_id,
                caller_employee_id=caller_emp_id,
                recommended_command=recommended,
            ) from exc

    return _enforce_worker_resume_boundary_contract(
        target_session_id=clean_sid,
        target_employee_id=target_emp_id,
        mode=mode,
        allow_override=not block_enabled,
    )

_ACTIVE_CALLBACK_CALLERS_FILENAME = ".active-callback-callers.json"
_ACTIVE_CALLBACK_CALLERS_LOCK_FILENAME = ".active-callback-callers.lock"
_ACTIVE_DISPATCHES_INDEX_FILENAME = "active-dispatches-by-caller.json"
_ACTIVE_DISPATCHES_INDEX_LOCK_FILENAME = "active-dispatches-by-caller.lock"
_ACTIVE_DISPATCH_INDEX_THREAD_LOCK = threading.Lock()
_CALLBACK_CLAIM_LOCKS_GUARD = threading.Lock()
_CALLBACK_CLAIM_THREAD_LOCKS: dict[str, threading.Lock] = {}
CALLBACK_INBOX_DEBOUNCE_MS = 400
CALLBACK_DELIVERING_STALE_S = 60.0
CALLBACK_HOOK_MAX_CHARS = 5500
_FLOCK_TIMEOUT_S = 10.0
CALLBACK_CLAIM_LOCK_TTL_S = 24 * 3600.0
_CLAIM_LOCK_CLEANUP_INTERVAL_S = 3600.0
_CLAIM_LOCK_CLEANUP_GUARD = threading.Lock()
_LAST_CLAIM_LOCK_CLEANUP_MONO: float = 0.0


def _iso_to_epoch_ms(raw: str | None) -> int | None:
    if not raw or not isinstance(raw, str):
        return None
    s = raw.strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        return int(datetime.fromisoformat(s).timestamp() * 1000)
    except ValueError:
        return None


def _safe_lock_token(session_id: str) -> str:
    return "".join(c if (c.isalnum() or c in "_-") else "_" for c in (session_id or "default"))


@contextlib.contextmanager
def _flock_path(lock_path: Path, *, timeout_s: float = _FLOCK_TIMEOUT_S) -> Iterator[None]:
    """跨平台带超时退避的进程级排他文件锁（Unix 用 ``fcntl.flock``，Windows 用 ``msvcrt.locking``）。"""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    locked_unix = False
    locked_win_msvcrt: Any = None
    try:
        deadline = time.monotonic() + max(0.0, float(timeout_s))
        delay = 0.01
        if fcntl is not None:
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    locked_unix = True
                    break
                except (BlockingIOError, OSError):
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise FileLockTimeoutError(
                            f"Timed out waiting for exclusive lock on {lock_path}"
                        ) from None
                    time.sleep(min(delay, remaining))
                    delay = min(delay * 1.5, 0.1)
        else:
            try:
                import msvcrt as _msvcrt
            except ImportError:
                _msvcrt = None
            if _msvcrt is not None:
                lock_mode = getattr(_msvcrt, "LK_NBLCK", getattr(_msvcrt, "LK_LOCK", 1))
                while True:
                    try:
                        os.lseek(fd, 0, os.SEEK_SET)
                        _msvcrt.locking(fd, lock_mode, 1)
                        locked_win_msvcrt = _msvcrt
                        break
                    except OSError:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise FileLockTimeoutError(
                                f"Timed out waiting for exclusive lock on {lock_path}"
                            ) from None
                        time.sleep(min(delay, remaining))
                        delay = min(delay * 1.5, 0.1)
        yield
    finally:
        if locked_unix and fcntl is not None:
            with contextlib.suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_UN)
        elif locked_win_msvcrt is not None:
            with contextlib.suppress(OSError):
                os.lseek(fd, 0, os.SEEK_SET)
                locked_win_msvcrt.locking(fd, locked_win_msvcrt.LK_UNLCK, 1)
        with contextlib.suppress(OSError):
            os.close(fd)


def cleanup_stale_callback_claim_locks(
    *,
    max_age_s: float = CALLBACK_CLAIM_LOCK_TTL_S,
    root: Path | None = None,
) -> int:
    """安全清理超过 TTL 且无活跃锁持有者的历史陈旧 ``.callback-claim-*.lock`` 孤儿锁文件。"""
    target_dir = root if root is not None else dispatch_store_dir_readonly()
    if not target_dir.is_dir():
        return 0
    now_s = time.time()
    ttl_s = max(0.0, float(max_age_s))
    removed = 0
    try:
        entries = list(os.scandir(target_dir))
    except OSError as exc:
        logger.warning("扫描陈旧回调认领锁目录失败：%s（%s）", target_dir, exc)
        return 0

    for entry in entries:
        name = entry.name
        if not (name.startswith(".callback-claim-") and name.endswith(".lock")):
            continue
        try:
            st = entry.stat(follow_symlinks=False)
        except OSError:
            continue
        if not stat.S_ISREG(st.st_mode):
            continue
        if (now_s - st.st_mtime) < ttl_s:
            continue

        lock_file = Path(entry.path)
        fd: int | None = None
        locked_unix = False
        locked_win: Any = None
        try:
            fd = os.open(str(lock_file), os.O_RDWR)
            if fcntl is not None:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    locked_unix = True
                except (BlockingIOError, OSError):
                    continue
            else:
                try:
                    import msvcrt as _msvcrt
                except ImportError:
                    _msvcrt = None
                if _msvcrt is not None:
                    try:
                        os.lseek(fd, 0, os.SEEK_SET)
                        _msvcrt.locking(fd, _msvcrt.LK_NBLCK, 1)
                        locked_win = _msvcrt
                    except OSError:
                        continue
            # 持排他锁后二次核验同 inode 与超时条件，确认无活跃持有者后再删除
            f_st = os.fstat(fd)
            try:
                p_st = os.stat(lock_file)
            except OSError:
                continue
            if f_st.st_ino != p_st.st_ino or (time.time() - f_st.st_mtime) < ttl_s:
                continue
            lock_file.unlink()
            removed += 1
        except FileNotFoundError:
            continue
        except OSError as exc:
            logger.warning("清理陈旧回调认领锁失败：%s（%s）", lock_file, exc)
        finally:
            if locked_unix and fcntl is not None and fd is not None:
                with contextlib.suppress(OSError):
                    fcntl.flock(fd, fcntl.LOCK_UN)
            elif locked_win is not None and fd is not None:
                with contextlib.suppress(OSError):
                    os.lseek(fd, 0, os.SEEK_SET)
                    locked_win.locking(fd, locked_win.LK_UNLCK, 1)
            if fd is not None:
                with contextlib.suppress(OSError):
                    os.close(fd)
    if removed > 0:
        logger.info("已安全清理 %d 个超过 %.0fs 且无持有者的陈旧回调认领锁文件", removed, ttl_s)
    return removed


def _maybe_cleanup_stale_callback_claim_locks() -> int:
    """按小时节流触发陈旧 ``.callback-claim-*.lock`` 清理（绝不在 readonly 路径调用）。"""
    global _LAST_CLAIM_LOCK_CLEANUP_MONO
    now_mono = time.monotonic()
    with _CLAIM_LOCK_CLEANUP_GUARD:
        if (now_mono - _LAST_CLAIM_LOCK_CLEANUP_MONO) < _CLAIM_LOCK_CLEANUP_INTERVAL_S:
            return 0
        _LAST_CLAIM_LOCK_CLEANUP_MONO = now_mono
    return cleanup_stale_callback_claim_locks()


@contextlib.contextmanager
def callback_claim_lock(caller_session_id: str) -> Iterator[None]:
    """跨线程 + 跨进程 OS 级排他锁：保护同一发起方会话的 CallbackInbox 认领与回滚。"""
    key = (caller_session_id or "").strip() or "_default"
    with _CALLBACK_CLAIM_LOCKS_GUARD:
        tlock = _CALLBACK_CLAIM_THREAD_LOCKS.get(key)
        if tlock is None:
            tlock = threading.Lock()
            _CALLBACK_CLAIM_THREAD_LOCKS[key] = tlock
    lock_path = dispatch_store_dir() / f".callback-claim-{_safe_lock_token(key)}.lock"
    with tlock, _flock_path(lock_path):
        yield


def _read_active_callback_callers_raw() -> tuple[set[str], bool]:
    index_path = dispatch_store_dir() / _ACTIVE_CALLBACK_CALLERS_FILENAME
    if not index_path.is_file():
        return set(), False
    try:
        data = json.loads(index_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return set(), False
        raw_callers = data.get("callers") or []
        callers = {str(c).strip() for c in raw_callers if isinstance(c, str) and c.strip()}
        return callers, bool(data.get("seeded"))
    except Exception as exc:  # noqa: BLE001
        logger.warning("读取活跃回调发起方索引失败：%s（%s）", index_path, exc)
        return set(), False


def _write_active_callback_callers_raw(callers: set[str], *, seeded: bool = True) -> None:
    index_path = dispatch_store_dir() / _ACTIVE_CALLBACK_CALLERS_FILENAME
    payload = {
        "version": 1,
        "seeded": seeded,
        "callers": sorted(c for c in callers if c),
    }
    atomic_write_text(
        index_path,
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        save_lkg=False,
        fsync=False,
    )


def _rebuild_active_callback_callers() -> set[str]:
    callers: set[str] = set()
    for job in list_dispatch_jobs(active_only=False):
        if job.status != "delivering":
            continue
        ds = (getattr(job, "delivery_state", "queued") or "queued").strip().lower()
        if ds in ("queued", "delivering") and job.caller_session_id:
            callers.add(job.caller_session_id)
    return callers


def register_active_callback_caller(caller_session_id: str) -> None:
    """将待投递回执的发起方会话登记到可重建轻索引 ``.active-callback-callers.json``。"""
    sid = (caller_session_id or "").strip()
    if not sid:
        return
    lock_path = dispatch_store_dir() / _ACTIVE_CALLBACK_CALLERS_LOCK_FILENAME
    with _flock_path(lock_path):
        callers, seeded = _read_active_callback_callers_raw()
        if not seeded:
            callers |= _rebuild_active_callback_callers()
        if sid not in callers or not seeded:
            callers.add(sid)
            _write_active_callback_callers_raw(callers, seeded=True)


def unregister_active_callback_caller(caller_session_id: str) -> None:
    """将已无可投递回执的发起方会话移出 ``.active-callback-callers.json``。"""
    sid = (caller_session_id or "").strip()
    if not sid:
        return
    lock_path = dispatch_store_dir() / _ACTIVE_CALLBACK_CALLERS_LOCK_FILENAME
    with _flock_path(lock_path):
        callers, seeded = _read_active_callback_callers_raw()
        if not seeded:
            callers |= _rebuild_active_callback_callers()
        if sid in callers or not seeded:
            callers.discard(sid)
            _write_active_callback_callers_raw(callers, seeded=True)


def list_active_callback_callers() -> set[str]:
    """读取存在待消化或投递中回执的发起方会话集合（未建索引时自动自愈重建一次）。"""
    callers, seeded = _read_active_callback_callers_raw()
    if seeded:
        return callers
    lock_path = dispatch_store_dir() / _ACTIVE_CALLBACK_CALLERS_LOCK_FILENAME
    with _flock_path(lock_path):
        callers, seeded = _read_active_callback_callers_raw()
        if seeded:
            return callers
        rebuilt = _rebuild_active_callback_callers()
        _write_active_callback_callers_raw(rebuilt, seeded=True)
        return rebuilt


def _refresh_caller_callback_index(caller_session_id: str) -> None:
    pending = list_callback_inbox_jobs(caller_session_id, states=("queued", "delivering"))
    if pending:
        register_active_callback_caller(caller_session_id)
    else:
        unregister_active_callback_caller(caller_session_id)


def _is_job_awaiting_callback(job: AsyncDispatchJob) -> bool:
    """判断单条派发单是否仍处于「运行中 = 尚未回传」（expects_callback=True 且非终态）。"""
    if not bool(getattr(job, "expects_callback", True)):
        return False
    st = (job.status or "").strip().lower()
    if st not in _DISPATCH_ACTIVE_STATUSES:
        return False
    ds = (getattr(job, "delivery_state", "queued") or "queued").strip().lower()
    if ds in ("delivered", "failed"):
        return False
    return not (getattr(job, "superseded_by", None) or getattr(job, "reaped_at", None))


def dispatch_active_index_dir_readonly() -> Path:
    """只读返回按父会话分组的轻量活跃派遣索引独立目录（绝不向 ``async_dispatches`` 写 sidecar）。"""
    return dispatch_store_dir_readonly().parent / "dispatch_active_index"


def _read_active_dispatches_index_state() -> (
    tuple[dict[str, list[str]], list[str], list[str], bool, bool]
):
    """读取活跃派发轻索引：返回 ``(by_caller, active_job_ids, reconcile_job_ids, seeded, all_active_seeded)``。"""
    index_path = dispatch_active_index_dir_readonly() / _ACTIVE_DISPATCHES_INDEX_FILENAME
    if not index_path.is_file():
        return {}, [], [], False, False
    try:
        data = json.loads(index_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return {}, [], [], False, False
        raw_map = data.get("by_caller") or {}
        if not isinstance(raw_map, dict):
            return {}, [], [], False, False
        cleaned: dict[str, list[str]] = {}
        for cid, jids in raw_map.items():
            if not isinstance(cid, str) or not cid.strip() or not isinstance(jids, list):
                continue
            vals = [str(j).strip() for j in jids if isinstance(j, str) and j.strip()]
            if vals:
                cleaned[cid.strip()] = sorted(set(vals))
        raw_active = data.get("active_job_ids")
        active_job_ids = (
            sorted({str(j).strip() for j in raw_active if isinstance(j, str) and j.strip()})
            if isinstance(raw_active, list)
            else []
        )
        raw_reconcile = data.get("reconcile_job_ids")
        reconcile_job_ids = (
            sorted({str(j).strip() for j in raw_reconcile if isinstance(j, str) and j.strip()})
            if isinstance(raw_reconcile, list)
            else []
        )
        seeded = bool(data.get("seeded"))
        all_active_seeded = bool(
            data.get("all_active_seeded") and isinstance(raw_active, list)
        )
        return cleaned, active_job_ids, reconcile_job_ids, seeded, all_active_seeded
    except Exception as exc:  # noqa: BLE001
        logger.warning("读取活跃派发索引失败：%s（%s）", index_path, exc)
        return {}, [], [], False, False


def _read_active_dispatches_index_raw() -> tuple[dict[str, list[str]], bool]:
    mapping, _active_jids, _reconcile_jids, seeded, _all_seeded = (
        _read_active_dispatches_index_state()
    )
    return mapping, seeded


def _write_active_dispatches_index_raw(
    mapping: dict[str, list[str]],
    *,
    seeded: bool = True,
    active_job_ids: Sequence[str] | None = None,
    reconcile_job_ids: Sequence[str] | None = None,
    all_active_seeded: bool | None = None,
) -> None:
    idx_dir = dispatch_active_index_dir_readonly()
    idx_dir.mkdir(parents=True, exist_ok=True)
    index_path = idx_dir / _ACTIVE_DISPATCHES_INDEX_FILENAME
    cleaned = {
        cid: sorted(set(jids))
        for cid, jids in sorted(mapping.items())
        if cid and jids
    }
    has_all_active = bool(
        all_active_seeded
        if all_active_seeded is not None
        else (active_job_ids is not None or reconcile_job_ids is not None)
    )
    payload: dict[str, Any] = {
        "version": 2 if has_all_active else 1,
        "seeded": seeded,
        "by_caller": cleaned,
    }
    if has_all_active:
        payload["all_active_seeded"] = True
        payload["active_job_ids"] = sorted(
            {str(j).strip() for j in (active_job_ids or ()) if str(j).strip()}
        )
        payload["reconcile_job_ids"] = sorted(
            {str(j).strip() for j in (reconcile_job_ids or ()) if str(j).strip()}
        )
    atomic_write_text(
        index_path,
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        save_lkg=False,
        fsync=False,
    )


def _extract_active_index_from_jobs(
    jobs: Sequence[AsyncDispatchJob],
) -> tuple[dict[str, list[str]], list[str], list[str]]:
    mapping: dict[str, list[str]] = {}
    active_set: set[str] = set()
    reconcile_set: set[str] = set()
    for job in jobs:
        jid = (job.job_id or "").strip()
        if not jid:
            continue
        st = (job.status or "").strip().lower()
        if st in _DISPATCH_ACTIVE_STATUSES:
            active_set.add(jid)
        elif _needs_superseded_reconcile(job):
            reconcile_set.add(jid)
        if _is_job_awaiting_callback(job):
            cid = (job.caller_session_id or "").strip()
            if cid:
                mapping.setdefault(cid, []).append(jid)
    return (
        {cid: sorted(set(jids)) for cid, jids in mapping.items()},
        sorted(active_set),
        sorted(reconcile_set),
    )


_ALL_CALLER_INDEX_FILENAME = "all-dispatches-by-caller.json"
# (abs_path, mtime_ns, size, by_caller_map)
_ALL_CALLER_INDEX_MEM_CACHE: tuple[str, int, int, dict[str, list[str]]] | None = None


def _read_all_caller_index_raw() -> tuple[dict[str, list[str]], bool]:
    global _ALL_CALLER_INDEX_MEM_CACHE
    index_path = dispatch_active_index_dir_readonly() / _ALL_CALLER_INDEX_FILENAME
    try:
        if not index_path.is_file():
            return {}, False
        st = os.stat(index_path)
    except OSError:
        return {}, False
    abs_p = os.path.abspath(index_path)
    with _DISPATCH_INDEX_LOCK:
        cached = _ALL_CALLER_INDEX_MEM_CACHE
        if cached is not None and cached[0] == abs_p and cached[1] == st.st_mtime_ns and cached[2] == st.st_size:
            return cached[3], True
    try:
        data = json.loads(index_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or not bool(data.get("seeded")):
            return {}, False
        raw_map = data.get("by_caller") or {}
        if not isinstance(raw_map, dict):
            return {}, False
        cleaned: dict[str, list[str]] = {}
        for cid, jids in raw_map.items():
            if not isinstance(cid, str) or not cid.strip() or not isinstance(jids, list):
                continue
            vals = [str(j).strip() for j in jids if isinstance(j, str) and j.strip()]
            if vals:
                cleaned[cid.strip()] = sorted(set(vals))
        with _DISPATCH_INDEX_LOCK:
            _ALL_CALLER_INDEX_MEM_CACHE = (abs_p, st.st_mtime_ns, st.st_size, cleaned)
        return cleaned, True
    except Exception as exc:  # noqa: BLE001
        logger.warning("读取全量发起方派发索引失败：%s（%s）", index_path, exc)
        return {}, False


def _write_all_caller_index_raw(mapping: dict[str, list[str]], *, seeded: bool = True) -> None:
    global _ALL_CALLER_INDEX_MEM_CACHE
    idx_dir = dispatch_active_index_dir_readonly()
    idx_dir.mkdir(parents=True, exist_ok=True)
    index_path = idx_dir / _ALL_CALLER_INDEX_FILENAME
    cleaned = {
        cid: sorted(set(jids))
        for cid, jids in sorted(mapping.items())
        if cid and jids
    }
    payload = {
        "version": 1,
        "seeded": seeded,
        "by_caller": cleaned,
    }
    atomic_write_text(
        index_path,
        json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
        save_lkg=False,
        fsync=False,
    )
    with contextlib.suppress(OSError):
        st = os.stat(index_path)
        with _DISPATCH_INDEX_LOCK:
            _ALL_CALLER_INDEX_MEM_CACHE = (
                os.path.abspath(index_path),
                st.st_mtime_ns,
                st.st_size,
                cleaned,
            )


def _extract_all_caller_index_from_jobs(
    jobs: Sequence[AsyncDispatchJob],
) -> dict[str, list[str]]:
    mapping: dict[str, list[str]] = {}
    for job in jobs:
        jid = (job.job_id or "").strip()
        cid = (job.caller_session_id or "").strip()
        if cid and jid:
            mapping.setdefault(cid, []).append(jid)
    return {cid: sorted(set(jids)) for cid, jids in mapping.items()}


def _sync_all_caller_index_for_job_locked(
    job: AsyncDispatchJob,
    *,
    all_jobs_for_rebuild: Sequence[AsyncDispatchJob] | None = None,
) -> None:
    """在已持 ``_ACTIVE_DISPATCH_INDEX_THREAD_LOCK`` + ``_flock_path`` 内增量维护全量发起方索引。"""
    cid = (job.caller_session_id or "").strip()
    jid = (job.job_id or "").strip()
    idx_path = dispatch_active_index_dir_readonly() / _ALL_CALLER_INDEX_FILENAME
    mapping, seeded = _read_all_caller_index_raw()
    if not seeded:
        jobs_src = (
            all_jobs_for_rebuild
            if all_jobs_for_rebuild is not None
            else _refresh_dispatch_bucket(dispatch_store_dir_readonly())
        )
        mapping = _extract_all_caller_index_from_jobs(jobs_src)
        if cid and jid:
            cur = set(mapping.get(cid, ()))
            cur.add(jid)
            mapping[cid] = sorted(cur)
        _write_all_caller_index_raw(mapping, seeded=True)
        return
    if cid and jid and jid not in mapping.get(cid, ()):
        updated = dict(mapping)
        cur = set(updated.get(cid, ()))
        cur.add(jid)
        updated[cid] = sorted(cur)
        _write_all_caller_index_raw(updated, seeded=True)
    elif idx_path.is_file():
        with contextlib.suppress(OSError):
            os.utime(idx_path, None)
            st = os.stat(idx_path)
            with _DISPATCH_INDEX_LOCK:
                global _ALL_CALLER_INDEX_MEM_CACHE
                _ALL_CALLER_INDEX_MEM_CACHE = (
                    os.path.abspath(idx_path),
                    st.st_mtime_ns,
                    st.st_size,
                    mapping,
                )


def _try_load_caller_jobs_from_index(
    root: Path,
    caller_session_id: str,
) -> list[AsyncDispatchJob] | None:
    """严格只读 O(单发起方任务数) 路径：仅在全量发起方索引新鲜时直接按 ID 加载该发起方历史单据。"""
    cid = (caller_session_id or "").strip()
    if not cid:
        return []
    idx_path = dispatch_active_index_dir_readonly() / _ALL_CALLER_INDEX_FILENAME
    try:
        if not idx_path.is_file():
            return None
        idx_st = os.stat(idx_path)
        root_st = os.stat(root)
        if idx_st.st_mtime_ns < root_st.st_mtime_ns:
            return None
    except OSError:
        return None
    mapping, seeded = _read_all_caller_index_raw()
    if not seeded:
        return None
    jids = mapping.get(cid)
    if not jids:
        return []
    loaded: list[AsyncDispatchJob] = []
    for jid in jids:
        job = load_dispatch_job(root / f"{jid}.json")
        if job is not None and job.caller_session_id == cid:
            loaded.append(job)
    return loaded


def _rebuild_active_dispatches_index_full() -> tuple[dict[str, list[str]], list[str], list[str]]:
    root = dispatch_store_dir_readonly()
    if not root.is_dir():
        return {}, [], []
    return _extract_active_index_from_jobs(_refresh_dispatch_bucket(root))


def _rebuild_active_dispatches_index() -> dict[str, list[str]]:
    return _rebuild_active_dispatches_index_full()[0]


def _persist_active_dispatches_index_from_jobs(jobs: Sequence[AsyncDispatchJob]) -> None:
    """将已计算的活跃集合原子落盘为 v2 轻索引，供后续跨进程与只读路径 O(活跃数) 秒级命中。"""
    idx_dir = dispatch_active_index_dir_readonly()
    try:
        idx_dir.mkdir(parents=True, exist_ok=True)
        lock_path = idx_dir / _ACTIVE_DISPATCHES_INDEX_LOCK_FILENAME
        mapping, active_jids, reconcile_jids = _extract_active_index_from_jobs(jobs)
        with _ACTIVE_DISPATCH_INDEX_THREAD_LOCK, _flock_path(lock_path):
            _write_active_dispatches_index_raw(
                mapping,
                seeded=True,
                active_job_ids=active_jids,
                reconcile_job_ids=reconcile_jids,
                all_active_seeded=True,
            )
    except Exception as exc:  # noqa: BLE001
        logger.warning("落盘活跃派发索引失败（%s）：%s", idx_dir, exc)


def _sync_active_dispatch_index_for_job(job: AsyncDispatchJob) -> None:
    """随 ``save_dispatch_job`` 维护按父会话与全站活跃 ID 的轻量活跃索引（v2）：
    索引不存在或未播种完整活跃列表时自动冷建落盘，已播种时 O(1) 增量维护并保活 mtime。
    """
    cid = (job.caller_session_id or "").strip()
    jid = (job.job_id or "").strip()
    should_be_active_caller = _is_job_awaiting_callback(job)
    should_be_active_status = (job.status or "").strip().lower() in _DISPATCH_ACTIVE_STATUSES
    should_be_reconcile = _needs_superseded_reconcile(job)
    idx_dir = dispatch_active_index_dir_readonly()
    idx_dir.mkdir(parents=True, exist_ok=True)
    idx_path = idx_dir / _ACTIVE_DISPATCHES_INDEX_FILENAME
    lock_path = idx_dir / _ACTIVE_DISPATCHES_INDEX_LOCK_FILENAME
    with _ACTIVE_DISPATCH_INDEX_THREAD_LOCK, _flock_path(lock_path):
        mapping, active_jids, reconcile_jids, seeded, all_active_seeded = (
            _read_active_dispatches_index_state()
        )
        if not seeded or not all_active_seeded:
            all_jobs_snapshot = _refresh_dispatch_bucket(dispatch_store_dir_readonly())
            mapping, active_jids, reconcile_jids = _extract_active_index_from_jobs(
                all_jobs_snapshot
            )
            active_set = set(active_jids)
            reconcile_set = set(reconcile_jids)
            if jid:
                if should_be_active_status:
                    active_set.add(jid)
                else:
                    active_set.discard(jid)
                if should_be_reconcile:
                    reconcile_set.add(jid)
                else:
                    reconcile_set.discard(jid)
            if cid and jid:
                cur_list = list(mapping.get(cid, []))
                if should_be_active_caller:
                    if jid not in cur_list:
                        cur_list.append(jid)
                        mapping[cid] = sorted(set(cur_list))
                else:
                    if jid in cur_list:
                        cur_list = [x for x in cur_list if x != jid]
                        if cur_list:
                            mapping[cid] = cur_list
                        else:
                            mapping.pop(cid, None)
            _write_active_dispatches_index_raw(
                mapping,
                seeded=True,
                active_job_ids=sorted(active_set),
                reconcile_job_ids=sorted(reconcile_set),
                all_active_seeded=True,
            )
            _sync_all_caller_index_for_job_locked(
                job, all_jobs_for_rebuild=all_jobs_snapshot
            )
            return

        changed = False
        active_set = set(active_jids)
        reconcile_set = set(reconcile_jids)
        if jid:
            if should_be_active_status:
                if jid not in active_set:
                    active_set.add(jid)
                    changed = True
            elif jid in active_set:
                active_set.discard(jid)
                changed = True
            if should_be_reconcile:
                if jid not in reconcile_set:
                    reconcile_set.add(jid)
                    changed = True
            elif jid in reconcile_set:
                reconcile_set.discard(jid)
                changed = True
        if cid and jid:
            cur_list = list(mapping.get(cid, []))
            if should_be_active_caller:
                if jid not in cur_list:
                    cur_list.append(jid)
                    mapping[cid] = sorted(set(cur_list))
                    changed = True
            else:
                if jid in cur_list:
                    cur_list = [x for x in cur_list if x != jid]
                    if cur_list:
                        mapping[cid] = cur_list
                    else:
                        mapping.pop(cid, None)
                    changed = True
        if changed:
            _write_active_dispatches_index_raw(
                mapping,
                seeded=True,
                active_job_ids=sorted(active_set),
                reconcile_job_ids=sorted(reconcile_set),
                all_active_seeded=True,
            )
        elif idx_path.is_file():
            # 无集合变化（如活跃任务更新字段或终态单重写）时同步刷新索引 mtime，
            # 防止 async_dispatches 目录 mtime 领先于索引文件导致后续只读查询被迫全量回退重建。
            with contextlib.suppress(OSError):
                os.utime(idx_path, None)
        _sync_all_caller_index_for_job_locked(job)


def _try_load_active_jobs_from_index(
    root: Path,
    *,
    reconcile: bool,
) -> list[AsyncDispatchJob] | None:
    """严格只读 O(活跃数) 路径：仅在轻索引覆盖全站活跃 ID 且 mtime 不落后于目录时直接按 ID 加载。"""
    idx_path = dispatch_active_index_dir_readonly() / _ACTIVE_DISPATCHES_INDEX_FILENAME
    try:
        if not idx_path.is_file():
            return None
        idx_st = os.stat(idx_path)
        root_st = os.stat(root)
        if idx_st.st_mtime_ns < root_st.st_mtime_ns:
            return None
    except OSError:
        return None
    _mapping, active_jids, reconcile_jids, seeded, all_active_seeded = (
        _read_active_dispatches_index_state()
    )
    if not (seeded and all_active_seeded):
        return None
    target_jids = (
        sorted(set(active_jids) | set(reconcile_jids))
        if reconcile
        else list(active_jids)
    )
    loaded: list[AsyncDispatchJob] = []
    with _DISPATCH_INDEX_LOCK:
        bucket = _get_dispatch_bucket(root, create=False)
    for jid in target_jids:
        fname = f"{jid}.json"
        jp = root / fname
        job: AsyncDispatchJob | None = None
        if bucket is not None:
            try:
                st = os.stat(jp)
                sig = (st.st_mtime_ns, st.st_size, st.st_ino)
            except OSError:
                continue
            with _DISPATCH_INDEX_LOCK:
                cached = bucket.entries.get(fname)
                if cached is not None and cached.sig == sig:
                    job = _clone_dispatch_job(cached.job)
        if job is None:
            job = _read_dispatch_job_file(jp)
        if job is not None:
            loaded.append(job)
    return loaded


def ensure_active_dispatch_index_initialized() -> dict[str, list[str]]:
    """供服务端启动预热或后台巡检显式触发活跃派发索引冷建与 v2 升级（非只读路径）。"""
    root = dispatch_store_dir_readonly()
    if not root.is_dir():
        return {}
    return list_active_dispatch_job_ids_by_caller(readonly=False)


def list_active_dispatch_job_ids_by_caller(*, readonly: bool = True) -> dict[str, list[str]]:
    """按父会话返回活跃（尚未回传）的 ``job_id`` 列表（优先命中轻量索引 O(活跃数)）。"""
    root = dispatch_store_dir_readonly()
    if not root.is_dir():
        return {}
    idx_dir = dispatch_active_index_dir_readonly()
    idx_path = idx_dir / _ACTIVE_DISPATCHES_INDEX_FILENAME
    try:
        if idx_path.is_file():
            idx_st = os.stat(idx_path)
            root_st = os.stat(root)
            if idx_st.st_mtime_ns >= root_st.st_mtime_ns:
                mapping, _active_jids, _reconcile_jids, seeded, all_active_seeded = (
                    _read_active_dispatches_index_state()
                )
                if seeded and (readonly or all_active_seeded):
                    return mapping
    except OSError as exc:
        logger.warning("探测活跃派发索引文件状态失败：%s（%s）", idx_path, exc)
    if readonly:
        return _rebuild_active_dispatches_index()
    all_jobs_snapshot = _refresh_dispatch_bucket(root)
    mapping, active_jids, reconcile_jids = _extract_active_index_from_jobs(all_jobs_snapshot)
    all_by_caller = _extract_all_caller_index_from_jobs(all_jobs_snapshot)
    try:
        idx_dir.mkdir(parents=True, exist_ok=True)
        lock_path = idx_dir / _ACTIVE_DISPATCHES_INDEX_LOCK_FILENAME
        with _ACTIVE_DISPATCH_INDEX_THREAD_LOCK, _flock_path(lock_path):
            _write_active_dispatches_index_raw(
                mapping,
                seeded=True,
                active_job_ids=active_jids,
                reconcile_job_ids=reconcile_jids,
                all_active_seeded=True,
            )
            _write_all_caller_index_raw(all_by_caller, seeded=True)
    except Exception as exc:  # noqa: BLE001
        logger.warning("冷建落盘活跃派发索引失败：%s（%s）", idx_path, exc)
    return mapping


def list_active_dispatches_for_caller(
    caller_session_id: str,
    *,
    readonly: bool = True,
) -> list[AsyncDispatchJob]:
    """按父会话 O(当前活跃数) 读取尚未回传的活跃派发单。"""
    cid = (caller_session_id or "").strip()
    if not cid:
        return []
    root = dispatch_store_dir_readonly()
    if not root.is_dir():
        return []
    by_caller = list_active_dispatch_job_ids_by_caller(readonly=readonly)
    jids = by_caller.get(cid) or []
    if not jids:
        return []
    active_jobs: list[AsyncDispatchJob] = []
    for jid in jids:
        job = load_dispatch_job(root / f"{jid}.json")
        if job is not None and job.caller_session_id == cid and _is_job_awaiting_callback(job):
            active_jobs.append(job)
    active_jobs.sort(key=lambda j: (j.created_at or "", j.job_id))
    return active_jobs


_OFFICIAL_PROFILE_DISPLAY_NAMES: dict[str, str] = {
    "agy": "Antigravity Official",
    "claude": "Claude Official",
    "codex": "Codex Official",
    "opencode": "OpenCode Official",
    "coreagent": "CoreAgent Built-in",
}


def resolve_dispatch_model_metadata(
    agent_type: str,
    *,
    role: str = "worker",
    explicit_model: str | None = None,
    requested_profile_id: str | None = None,
    profile_obj: Any = None,
    resolved_model: str | None = None,
) -> dict[str, str | None]:
    """统一解析派遣元数据 ``profile_id`` / ``profile_name`` / ``model`` / ``model_source``。"""
    clean_agent = str(agent_type or "").strip().lower() or "claude"
    clean_explicit = (explicit_model or "").strip() or None
    clean_resolved = (resolved_model or "").strip() or None
    clean_pid = (requested_profile_id or "").strip() or None
    profile_name: str | None = None
    profile_default_model: str | None = None

    if profile_obj is not None:
        clean_pid = str(getattr(profile_obj, "id", None) or clean_pid or "").strip() or None
        profile_name = str(getattr(profile_obj, "name", None) or "").strip() or None
        profile_default_model = str(getattr(profile_obj, "default_model", None) or "").strip() or None

    with contextlib.suppress(Exception):
        from frago.init.profile_manager import (
            MAIN_ROLE,
            OFFICIAL_ID,
            WORKER_ROLE,
            get_harness_main_binding,
            get_harness_native_model,
            get_harness_worker_binding,
            get_profile,
            load_profiles,
            resolve_harness_effective_model,
        )

        target_role = WORKER_ROLE if str(role or "").strip().lower() == WORKER_ROLE else MAIN_ROLE
        store = load_profiles()
        by_id = {p.id: p for p in store.profiles}

        if clean_pid is None:
            if target_role == WORKER_ROLE:
                wb = get_harness_worker_binding(store, clean_agent)
                active_binding = get_harness_main_binding(store, clean_agent) if wb == "follow" else wb
            else:
                active_binding = get_harness_main_binding(store, clean_agent)
            clean_pid = active_binding or OFFICIAL_ID

        if clean_pid == OFFICIAL_ID:
            profile_name = profile_name or _OFFICIAL_PROFILE_DISPLAY_NAMES.get(
                clean_agent, f"{clean_agent} Official"
            )
        else:
            prof = profile_obj if profile_obj is not None else (by_id.get(clean_pid) or get_profile(clean_pid))
            if prof is not None:
                clean_pid = prof.id
                profile_name = profile_name or (prof.name or prof.id)
                profile_default_model = profile_default_model or ((prof.default_model or "").strip() or None)

        if clean_explicit is not None:
            return {
                "profile_id": clean_pid,
                "profile_name": profile_name,
                "model": clean_explicit,
                "model_source": "explicit",
            }

        if clean_pid and clean_pid != OFFICIAL_ID and profile_default_model:
            return {
                "profile_id": clean_pid,
                "profile_name": profile_name,
                "model": clean_resolved or profile_default_model,
                "model_source": "profile_default",
            }

        native_role_model = (
            get_harness_native_model(store, clean_agent, WORKER_ROLE)
            if target_role == WORKER_ROLE
            else get_harness_native_model(store, clean_agent, MAIN_ROLE)
        )
        if not native_role_model and target_role == WORKER_ROLE:
            wb = get_harness_worker_binding(store, clean_agent)
            if wb == "follow":
                native_role_model = get_harness_native_model(store, clean_agent, MAIN_ROLE)

        effective = clean_resolved or resolve_harness_effective_model(
            clean_agent, role=target_role, store=store
        )
        if effective:
            if native_role_model and effective == native_role_model:
                return {
                    "profile_id": clean_pid,
                    "profile_name": profile_name,
                    "model": effective,
                    "model_source": "role_default",
                }
            return {
                "profile_id": clean_pid,
                "profile_name": profile_name,
                "model": effective,
                "model_source": "profile_default" if (clean_pid and clean_pid != OFFICIAL_ID) else "role_default",
            }

    if clean_explicit is not None:
        return {
            "profile_id": clean_pid or "official",
            "profile_name": profile_name or _OFFICIAL_PROFILE_DISPLAY_NAMES.get(clean_agent),
            "model": clean_explicit,
            "model_source": "explicit",
        }
    if clean_resolved is not None:
        return {
            "profile_id": clean_pid or "official",
            "profile_name": profile_name or _OFFICIAL_PROFILE_DISPLAY_NAMES.get(clean_agent),
            "model": clean_resolved,
            "model_source": "profile_default" if (clean_pid and clean_pid != "official") else "role_default",
        }
    return {
        "profile_id": clean_pid or "official",
        "profile_name": profile_name or _OFFICIAL_PROFILE_DISPLAY_NAMES.get(clean_agent),
        "model": None,
        "model_source": "harness_default" if (clean_pid in (None, "official")) else "unknown",
    }


def _is_claim_based_new_dispatch(agent: str, mode: str, resume: str | None) -> bool:
    clean_agent = str(agent or "").strip().lower()
    clean_mode = str(mode or "").strip().lower()
    return (
        clean_agent in ("agy", "codex", "opencode")
        and not (resume and str(resume).strip())
        and clean_mode in ("new", "invoke", "ask", "clone")
    )


def notify_dispatch_updated(
    caller_session_id: str,
    *,
    job_id: str | None = None,
    dispatch_rev: int | None = None,
) -> None:
    """在 5 个关键状态节点向父会话实时推送 ``SESSION_UPDATED(reason=dispatch_updated)``。"""
    cid = (caller_session_id or "").strip()
    if not cid:
        return
    rev = int(dispatch_rev) if dispatch_rev is not None else get_caller_dispatch_rev(cid)
    with contextlib.suppress(Exception):
        from frago.server.services import callback_inbox_dispatcher, workbench_queue

        if workbench_queue.is_server_process():
            callback_inbox_dispatcher.broadcast_dispatch_updated(
                cid,
                job_id=job_id,
                dispatch_rev=rev,
            )
            return

    port: int | None = None
    with contextlib.suppress(Exception):
        port = _local_server_wakeup_port()
    if port is None:
        return
    with contextlib.suppress(Exception):
        import urllib.parse
        import urllib.request

        url = (
            f"http://127.0.0.1:{port}/api/workbench/sessions/"
            f"{urllib.parse.quote(cid, safe='')}/dispatches/notify"
        )
        body = json.dumps(
            {"job_id": job_id, "dispatch_rev": rev},
            ensure_ascii=False,
        ).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=1.5):
            pass


def cancel_active_dispatches_for_target(
    target_session_id: str,
    *,
    reason: str = "Stopped by user",
) -> list[AsyncDispatchJob]:
    """人类手动停止子会话时，原子将尚未产出结果（``execution_completed_at is None``）的活跃派发单立即收口为 ``cancelled``。

    已产出结果的派发单（``execution_completed_at`` 非空或已进入 ``delivering``）严格保留进回传队列，绝不丢失成果。
    """
    tid = (target_session_id or "").strip()
    if not tid:
        return []
    root = dispatch_store_dir_readonly()
    if not root.is_dir():
        return []
    candidates: list[AsyncDispatchJob] = []
    for raw_job in _refresh_dispatch_bucket(root):
        if raw_job.status not in ("queued", "pending", "running"):
            continue
        if raw_job.target_session_id != tid and (raw_job.launch_handle or "") != tid:
            continue
        if getattr(raw_job, "execution_completed_at", None):
            continue
        candidates.append(_clone_dispatch_job(raw_job))

    cancelled: list[AsyncDispatchJob] = []
    for cand in candidates:
        job_path = dispatch_store_dir() / f"{cand.job_id}.json"
        caller_sid = ""
        with locked_file(job_path):
            persisted = load_dispatch_job(job_path)
            if persisted is None:
                continue
            if persisted.status not in ("queued", "pending", "running"):
                continue
            if getattr(persisted, "execution_completed_at", None):
                continue
            cur_ds = (getattr(persisted, "delivery_state", "queued") or "queued").strip().lower()
            if cur_ds == "delivered":
                continue
            now_iso = _utc_now()
            persisted.status = "cancelled"
            persisted.delivery_state = "failed"
            persisted.delivery_failure_kind = "permanent"
            persisted.failure_kind = "permanent"
            persisted.next_retry_at = None
            persisted.cancelled_at = now_iso
            persisted.completed_at = persisted.completed_at or now_iso
            persisted.cancel_reason = reason
            persisted.error = reason
            if getattr(persisted, "wait_disposition", None) is not None:
                persisted.prior_wait_disposition = persisted.wait_disposition
                persisted.wait_disposition = None
            caller_sid = (persisted.caller_session_id or "").strip()
            save_dispatch_job(persisted)
            cancelled.append(persisted)
        if caller_sid:
            with contextlib.suppress(Exception):
                _refresh_caller_callback_index(caller_sid)
            notify_dispatch_updated(caller_sid, job_id=cand.job_id)
    return cancelled


def list_callback_inbox_jobs(
    caller_session_id: str,
    *,
    states: tuple[str, ...] = ("queued",),
    readonly: bool = False,
) -> list[AsyncDispatchJob]:
    """``CallbackInbox`` 权威视图投影：直接由 ``AsyncDispatchJob`` 账本投影，零影子状态机。

    只投影已结束后台执行进入 ``status == "delivering"``（或历史未收口的 queued/delivering 单据，
    严格排除仍在跑的 ``pending`` / ``running`` 以及终态 ``completed`` / ``failed`` / ``superseded`` /
    ``cancelled``）。
    """
    sid = (caller_session_id or "").strip()
    if not sid:
        return []
    # 极速短路：若可重建轻索引 `.active-callback-callers.json` 已播种且不旧于账本目录，
    # 且目标发起方不在待消化集合中，直接 O(1) 返回空列表（避免短命 hook 进程冷扫数千历史 JSON）。
    root = dispatch_store_dir_readonly()
    idx_path = root / _ACTIVE_CALLBACK_CALLERS_FILENAME
    try:
        if idx_path.is_file() and root.is_dir():
            idx_st = os.stat(idx_path)
            root_st = os.stat(root)
            if idx_st.st_mtime_ns >= root_st.st_mtime_ns:
                callers, seeded = _read_active_callback_callers_raw()
                if seeded and sid not in callers:
                    return []
    except OSError:
        pass
    allowed = {s.strip().lower() for s in states}
    matched: list[AsyncDispatchJob] = []
    for job in list_dispatch_jobs(
        caller_session_id=sid,
        active_only=True,
        _reconcile=not readonly,
    ):
        st = (job.status or "").strip().lower()
        if st != "delivering":
            continue
        ds = (getattr(job, "delivery_state", "queued") or "queued").strip().lower()
        if ds not in allowed:
            continue
        matched.append(job)
    matched.sort(
        key=lambda j: (
            j.worker_finished_at or j.updated_at or j.created_at,
            j.created_at,
            j.job_id,
        )
    )
    return matched


@ontological_action(_CLAIM_CALLBACK_INBOX_CONTRACT)
def claim_callback_inbox(
    caller_session_id: str,  # noqa: ARG001 — 契约谓词校验 caller_session_id
    delivery_channel: str,
    job_ids: list[str],
    *,
    prior_states: Mapping[str, str],  # noqa: ARG001 — 契约谓词校验已持久化态
    has_human_next_task: bool = False,  # noqa: ARG001 — 契约谓词校验三类优先级硬闸
    blocked_by_card: bool = False,  # noqa: ARG001
    is_session_busy: bool = False,  # noqa: ARG001
    enqueue_to_next_task: bool = False,  # noqa: ARG001 — 物理分轨硬不变量
) -> list[str]:
    """挂载 Ring 3 ``claim_callback_inbox`` 契约护栏的原子批量认领动作（``queued → delivering``）。"""
    claimed: list[str] = []
    for raw_jid in job_ids:
        jid = str(raw_jid).strip()
        job = load_dispatch_job(jid)
        if job is None:
            raise ActionContractError(f"Dispatch job '{jid}' does not exist; cannot claim callback.")
        cur_ds = (getattr(job, "delivery_state", "queued") or "queued").strip().lower()
        record_callback_delivery_outcome(
            jid,
            from_state="queued",
            to_state="delivering",
            prior_delivery_state=cur_ds,
        )
        updated = load_dispatch_job(jid)
        if updated is not None:
            updated.delivery_channel = delivery_channel
            save_dispatch_job(updated)
        claimed.append(jid)
    return claimed


def recover_stale_delivering_callbacks(
    caller_session_id: str,
    *,
    stale_after_s: float = CALLBACK_DELIVERING_STALE_S,
    now_ts: float | None = None,
) -> list[str]:
    """对超时停留在 ``delivering``（进程崩毁/卡死）的回执执行安全自愈退回 ``queued``。"""
    now_ms = int((float(now_ts) if now_ts is not None else time.time()) * 1000)
    threshold_ms = int(max(1.0, stale_after_s) * 1000)
    recovered: list[str] = []
    for job in list_callback_inbox_jobs(caller_session_id, states=("delivering",)):
        updated_ms = _iso_to_epoch_ms(job.updated_at)
        if updated_ms is None or (now_ms - updated_ms) < threshold_ms:
            continue
        record_callback_delivery_outcome(
            job.job_id,
            from_state="delivering",
            to_state="queued",
            reason=f"Recovered stale delivering state after {int(stale_after_s)}s",
            prior_delivery_state="delivering",
        )
        recovered.append(job.job_id)
    return recovered


def _is_salvageable_transient_failed_job(
    job: AsyncDispatchJob,
    *,
    now_ts: float | None = None,
) -> bool:
    """Return True if an ``exit_code == 0`` transient-failed job is within 24h salvage/piggyback window."""
    if os.environ.get("FRAGO_CALLBACK_REBOOT_SALVAGE", "1").strip().lower() in {"0", "false", "no", "off"}:
        return False
    if int(getattr(job, "exit_code", 0) or 0) != 0:
        return False
    if (getattr(job, "delivery_state", "") or "").strip().lower() != "failed":
        return False
    if (getattr(job, "delivery_failure_kind", None) or "").strip().lower() == "permanent":
        return False
    if (getattr(job, "failure_kind", None) or "").strip().lower() == "permanent":
        return False
    if getattr(job, "reaped_at", None) or getattr(job, "reap_reason", None):
        return False
    if (job.status or "").strip().lower() in ("completed", "cancelled", "superseded"):
        return False
    now = float(now_ts) if now_ts is not None else time.time()
    ref_ts = _parse_utc_ts(
        job.worker_finished_at or job.execution_completed_at or job.updated_at or job.created_at
    )
    if ref_ts is None:
        return False
    return (now - ref_ts) <= RECOVERABLE_FAILED_WINDOW_SECONDS


def claim_ready_callbacks_for_session(
    caller_session_id: str,
    *,
    delivery_channel: str,
    has_human_next_task: bool = False,
    blocked_by_card: bool = False,
    is_session_busy: bool = False,
    debounce_ms: int = 0,
    stale_after_s: float = CALLBACK_DELIVERING_STALE_S,
) -> list[AsyncDispatchJob]:
    """在跨进程 ``flock`` 保护下原子认领当前发起方会话就绪的 ``CallbackInbox`` 批次。"""
    sid = (caller_session_id or "").strip()
    if not sid:
        return []
    with callback_claim_lock(sid):
        recover_stale_delivering_callbacks(sid, stale_after_s=stale_after_s)
        # Top-3 hook_piggyback ride-along: salvage exit_code=0 transient-failed jobs within 24h
        # via legal failed -> queued transition so completed reports are never lost.
        if delivery_channel == "hook_piggyback":
            now_s = time.time()
            for failed_job in list_callback_inbox_jobs(sid, states=("failed",)):
                if not _is_salvageable_transient_failed_job(failed_job, now_ts=now_s):
                    continue
                with contextlib.suppress(ActionContractError):
                    record_callback_delivery_outcome(
                        failed_job.job_id,
                        from_state="failed",
                        to_state="queued",
                        reason="hook_piggyback salvage of transient-failed exit_code=0 job",
                        prior_delivery_state="failed",
                        failure_kind="transient",
                        next_retry_at=None,
                    )
        queued = list_callback_inbox_jobs(sid, states=("queued",))
        now_epoch_s = time.time()
        queued = [
            j
            for j in queued
            if delivery_channel == "hook_piggyback"
            or not j.next_retry_at
            or (_parse_utc_ts(j.next_retry_at) or 0.0) <= now_epoch_s
        ]
        if not queued:
            _refresh_caller_callback_index(sid)
            return []
        if delivery_channel == "idle_batch" and debounce_ms > 0:
            now_ms = int(time.time() * 1000)
            newest_ms = max(
                (
                    _iso_to_epoch_ms(j.worker_finished_at)
                    or _iso_to_epoch_ms(j.updated_at)
                    or _iso_to_epoch_ms(j.created_at)
                    or now_ms
                )
                for j in queued
            )
            if (now_ms - newest_ms) < debounce_ms:
                return []
        job_ids = [j.job_id for j in queued]
        prior_states = {j.job_id: (j.delivery_state or "queued") for j in queued}
        claim_callback_inbox(
            sid,
            delivery_channel,
            job_ids,
            prior_states=prior_states,
            has_human_next_task=has_human_next_task,
            blocked_by_card=blocked_by_card,
            is_session_busy=is_session_busy,
            enqueue_to_next_task=False,
        )
        claimed_jobs: list[AsyncDispatchJob] = []
        for jid in job_ids:
            reloaded = load_dispatch_job(jid)
            if reloaded is not None:
                claimed_jobs.append(reloaded)
        return claimed_jobs


def finalize_claimed_callbacks(
    caller_session_id: str,
    jobs: Sequence[AsyncDispatchJob],
    *,
    success: bool,
    reason: str | None = None,
) -> None:
    """将已认领的 ``delivering`` 回执批次统一推进至 ``delivered`` 终态，或失败回滚为 ``queued``。"""
    sid = (caller_session_id or "").strip()
    if not sid or not jobs:
        return
    with callback_claim_lock(sid):
        for item in jobs:
            cur = load_dispatch_job(item.job_id)
            if cur is None:
                continue
            cur_ds = (getattr(cur, "delivery_state", "queued") or "queued").strip().lower()
            if success:
                if cur_ds == "queued":
                    record_callback_delivery_outcome(
                        cur.job_id,
                        from_state="queued",
                        to_state="delivering",
                        prior_delivery_state=cur_ds,
                    )
                    cur = load_dispatch_job(cur.job_id) or cur
                    cur_ds = (cur.delivery_state or "delivering").strip().lower()
                if cur_ds == "delivering":
                    record_callback_delivery_outcome(
                        cur.job_id,
                        from_state="delivering",
                        to_state="delivered",
                        prior_delivery_state=cur_ds,
                    )
                    cur = load_dispatch_job(cur.job_id) or cur
                if (cur.delivery_state or "").strip().lower() == "delivered":
                    target_status = "completed" if cur.exit_code == 0 else "failed"
                    finalize_dispatch_job(
                        cur.job_id,
                        exit_code=cur.exit_code,
                        delivery_state="delivered",
                        job_status=target_status,
                        prior_delivery_state="delivered",
                    )
            else:
                if cur_ds == "delivering":
                    err_text = reason or "Deferred back to CallbackInbox"
                    is_deferred_yield = err_text.startswith("Deferred:")
                    if is_deferred_yield:
                        record_callback_delivery_outcome(
                            cur.job_id,
                            from_state="delivering",
                            to_state="queued",
                            reason=err_text,
                            prior_delivery_state=cur_ds,
                        )
                    else:
                        now_ts = time.time()
                        cur_boot_epoch = get_host_boot_time_epoch()
                        prev_boot_epoch = getattr(cur, "last_attempt_host_boot_epoch", None)
                        rebooted_since_attempt = has_host_rebooted_since(
                            prev_boot_epoch, current_boot_epoch=cur_boot_epoch
                        )
                        # Downtime stripping: measure active retry elapsed strictly from
                        # active_retry_window_started_at (NEVER raw wall-clock since worker_finished_at),
                        # and reset the active retry window whenever a host reboot occurred.
                        active_started_iso = getattr(cur, "active_retry_window_started_at", None)
                        if rebooted_since_attempt or not active_started_iso:
                            active_started_ts = now_ts
                            active_started_iso = _utc_iso_from_ts(now_ts)
                        else:
                            active_started_ts = _parse_utc_ts(active_started_iso) or now_ts

                        # Persist updated active window anchor & host boot epoch on disk
                        jp = dispatch_store_dir() / f"{cur.job_id}.json"
                        with locked_file(jp):
                            disk_j = load_dispatch_job(jp)
                            if disk_j is not None:
                                disk_j.active_retry_window_started_at = active_started_iso
                                if cur_boot_epoch is not None:
                                    disk_j.last_attempt_host_boot_epoch = cur_boot_epoch
                                if rebooted_since_attempt and not _is_permanent_callback_error(err_text):
                                    # Reset attempt counter across host reboot so first post-reboot cold fail
                                    # never immediately trips at attempts==2.
                                    disk_j.delivery_attempts = 0
                                save_dispatch_job(disk_j)
                                cur = disk_j

                        next_attempts = int(getattr(cur, "delivery_attempts", 0) or 0) + 1
                        is_permanent = _is_permanent_callback_error(err_text)
                        elapsed_s = max(0.0, now_ts - active_started_ts)
                        in_reboot_window = is_in_post_reboot_recovery_window(now_ts=now_ts)
                        tripped = (
                            (is_permanent and next_attempts >= CALLBACK_PERMANENT_MAX_ATTEMPTS)
                            or (next_attempts >= CALLBACK_TRANSIENT_MAX_ATTEMPTS)
                            or (
                                not in_reboot_window
                                and next_attempts >= 2
                                and elapsed_s >= CALLBACK_MAX_RETRY_WINDOW_S
                            )
                        )
                        failure_kind = "permanent" if is_permanent else "transient"
                        if tripped:
                            circuit_reason = (
                                f"Callback circuit breaker tripped ({failure_kind}, attempts={next_attempts}): "
                                f"{err_text}"
                            )
                            record_callback_delivery_outcome(
                                cur.job_id,
                                from_state="delivering",
                                to_state="failed",
                                reason=circuit_reason,
                                prior_delivery_state=cur_ds,
                                failure_kind=failure_kind,
                                next_retry_at=None,
                            )
                            # Protect exit_code == 0 completed jobs on transient exhaustion:
                            # keep job.status == "delivering" & failure_kind == "transient" so
                            # 24h salvage & hook_piggyback ride-along remain available!
                            logger.error(
                                "[callback_circuit_breaker] job=%s caller=%s tripped (%s, attempts=%d, active_elapsed=%.0fs, exit_code=%s): %s",
                                cur.job_id,
                                sid,
                                failure_kind,
                                next_attempts,
                                elapsed_s,
                                cur.exit_code,
                                err_text,
                            )
                        else:
                            record_callback_delivery_outcome(
                                cur.job_id,
                                from_state="delivering",
                                to_state="queued",
                                reason=err_text,
                                prior_delivery_state=cur_ds,
                                failure_kind=failure_kind,
                                next_retry_at=_compute_next_retry_at(next_attempts - 1, now_ts=now_ts),
                            )
        _refresh_caller_callback_index(sid)


@ontological_action(_RECORD_DELIVERY_OUTCOME_CONTRACT)
def record_callback_delivery_outcome(
    job_id: str,
    from_state: str,
    to_state: str,
    reason: str | None = None,
    *,
    # `prior_delivery_state` 只给契约谓词读（调用方注入的持久态）；函数体不读它——
    # 它管的是「这次跃迁准不准」，不是「这份任务单怎么写」。
    prior_delivery_state: str | None = None,  # noqa: ARG001
    failure_kind: str | None = None,
    next_retry_at: str | None = None,
) -> str:
    """挂载 Ring 3 契约护栏的送达结果跃迁记录动作。

    ``prior_delivery_state`` 是**调用方从持久化派发单上读到的当前态**，必须由调用方注入：
    本体层不认业务落点，不自己去磁盘上找这份任务单（那是 ``load_dispatch_job`` 的事，
    落点也只此一处）。不注入或与 ``from_state`` 对不上，契约当场拒绝——这正是「谁都可以
    声称自己是从 queued 来的」这类伪造跃迁的拦截点。
    """
    job_path = dispatch_store_dir() / f"{job_id}.json"
    with locked_file(job_path):
        job = load_dispatch_job(job_path)
        if job is None:
            # 「这份任务单得在」这条判据从前由本体层读盘时顺手兜住；本体层改成纯函数之后，
            # 它落到这里——有存储访问权的是本函数，不是契约谓词。少了它，对一份不存在的
            # 任务单调用本动作会静默返回，看起来像成功。
            raise ActionContractError(
                f"Dispatch job '{job_id}' does not exist; cannot record a delivery outcome for it."
            )
        persisted_state = (getattr(job, "delivery_state", None) or "").strip()
        if persisted_state == "delivered":
            raise ActionContractError(
                f"Dispatch job '{job_id}' is already in terminal delivery_state 'delivered'; "
                f"cannot transition to '{to_state}'."
            )
        if persisted_state != from_state:
            raise ActionContractError(
                f"Dispatch job '{job_id}' persisted delivery_state is '{persisted_state}', "
                f"expected '{from_state}' for transition to '{to_state}'."
            )
        job.delivery_state = to_state
        if from_state == "delivering":
            job.delivery_attempts = getattr(job, "delivery_attempts", 0) + 1
        if reason:
            job.delivery_error = reason
        norm_kind = str(failure_kind).strip().lower() if failure_kind else None
        if to_state == "delivered":
            job.delivered_at = _utc_now()
            job.delivery_failure_kind = None
            job.failure_kind = None
            job.next_retry_at = None
            if getattr(job, "wait_disposition", None) is not None:
                if not getattr(job, "prior_wait_disposition", None):
                    job.prior_wait_disposition = job.wait_disposition
                job.wait_disposition = None
            job.unreachable_since = None
            job.unreachable_scan_count = 0
        elif to_state == "failed":
            if getattr(job, "wait_disposition", None) is not None and not getattr(
                job, "prior_wait_disposition", None
            ):
                job.prior_wait_disposition = job.wait_disposition
            if norm_kind:
                job.delivery_failure_kind = norm_kind
                job.failure_kind = norm_kind
            job.next_retry_at = None
        elif to_state == "queued":
            if norm_kind:
                job.delivery_failure_kind = norm_kind
                job.failure_kind = norm_kind
            job.next_retry_at = next_retry_at
        save_dispatch_job(job)
    return to_state


@ontological_action(_FINALIZE_DISPATCH_JOB_CONTRACT)
def finalize_dispatch_job(
    job_id: str,
    exit_code: int | None,
    delivery_state: str,
    job_status: str,
    *,
    prior_delivery_state: str | None = None,  # noqa: ARG001 — 同上：只给契约谓词读
) -> str:
    """挂载 Ring 3 契约护栏的派发单终态收口动作。

    ``prior_delivery_state`` 同 :func:`record_callback_delivery_outcome`：由调用方从
    ``load_dispatch_job`` 读到的持久态注入，本体层不读盘。
    """
    job_path = dispatch_store_dir() / f"{job_id}.json"
    with locked_file(job_path):
        job = load_dispatch_job(job_path)
        if job is None:
            # 同 record_callback_delivery_outcome：任务单必须在，这条判据随本体层去读盘
            # 一起移到了这里（有存储访问权的地方）。
            raise ActionContractError(
                f"Dispatch job '{job_id}' does not exist; cannot finalize it."
            )
        persisted_state = (getattr(job, "delivery_state", None) or "").strip()
        if persisted_state == "delivered" and delivery_state != "delivered":
            raise ActionContractError(
                f"Dispatch job '{job_id}' is already 'delivered' on disk; "
                f"refusing to finalize as delivery_state='{delivery_state}' (job_status='{job_status}')."
            )
        if persisted_state != delivery_state:
            raise ActionContractError(
                f"Dispatch job '{job_id}' persisted delivery_state is '{persisted_state}', "
                f"expected '{delivery_state}' for finalization."
            )
        job.exit_code = int(exit_code or 0)
        job.delivery_state = delivery_state
        job.status = job_status
        job.completed_at = job.completed_at or _utc_now()
        if delivery_state == "delivered":
            job.next_retry_at = None
            job.delivery_failure_kind = None
            job.failure_kind = None
            if getattr(job, "wait_disposition", None) is not None:
                if not getattr(job, "prior_wait_disposition", None):
                    job.prior_wait_disposition = job.wait_disposition
                job.wait_disposition = None
            job.unreachable_since = None
            job.unreachable_scan_count = 0
        elif delivery_state == "failed" or job_status == "failed":
            if getattr(job, "wait_disposition", None) is not None:
                if not getattr(job, "prior_wait_disposition", None):
                    job.prior_wait_disposition = job.wait_disposition
                job.wait_disposition = None
            job.next_retry_at = None
        save_dispatch_job(job)
        caller_sid_to_notify = (job.caller_session_id or "").strip()
    if caller_sid_to_notify:
        notify_dispatch_updated(caller_sid_to_notify, job_id=job_id)
    return job_status


def _converge_job_to_delivered_locked(
    job_id: str,
    *,
    exit_code: int | None = None,
    allow_from_failed_reason: str | None = None,
) -> AsyncDispatchJob | None:
    """在持 ``locked_file(job_path)`` 临界区内依据磁盘最新真态收敛派发单至 ``delivered`` 终态。

    全程不硬编码 ``prior_delivery_state``，所有跃迁均以锁内实时回读的磁盘 ``delivery_state``
    作为权威前态；若磁盘已是 ``delivered`` 且终态一致则幂等返回。
    """
    job_path = dispatch_store_dir() / f"{job_id}.json"
    with locked_file(job_path):
        persisted = load_dispatch_job(job_path)
        if persisted is None:
            return None

        cur_state = (getattr(persisted, "delivery_state", None) or "").strip()
        if cur_state == "failed" and allow_from_failed_reason:
            record_callback_delivery_outcome(
                persisted.job_id,
                from_state=cur_state,
                to_state="queued",
                reason=allow_from_failed_reason,
                prior_delivery_state=cur_state,
                failure_kind="transient",
                next_retry_at=None,
            )
            persisted = load_dispatch_job(job_path)
            if persisted is None:
                return None
            cur_state = (getattr(persisted, "delivery_state", None) or "").strip()

        if cur_state == "queued":
            record_callback_delivery_outcome(
                persisted.job_id,
                from_state=cur_state,
                to_state="delivering",
                prior_delivery_state=cur_state,
            )
            persisted = load_dispatch_job(job_path)
            if persisted is None:
                return None
            cur_state = (getattr(persisted, "delivery_state", None) or "").strip()

        if cur_state == "delivering":
            record_callback_delivery_outcome(
                persisted.job_id,
                from_state=cur_state,
                to_state="delivered",
                prior_delivery_state=cur_state,
            )
            persisted = load_dispatch_job(job_path)
            if persisted is None:
                return None
            cur_state = (getattr(persisted, "delivery_state", None) or "").strip()

        if cur_state == "delivered":
            final_exit = int(persisted.exit_code or 0) if exit_code is None else int(exit_code)
            target_status = "completed" if final_exit == 0 else "failed"
            if (
                persisted.status != target_status
                or persisted.completed_at is None
                or int(persisted.exit_code or 0) != final_exit
            ):
                finalize_dispatch_job(
                    persisted.job_id,
                    exit_code=final_exit,
                    delivery_state=cur_state,
                    job_status=target_status,
                    prior_delivery_state=cur_state,
                )
                persisted = load_dispatch_job(job_path) or persisted
        return persisted


def _mark_job_superseded(
    job: AsyncDispatchJob,
    *,
    superseded_by: str | None = None,
    reason: str | None = None,
    close_stale_agy: bool = True,
) -> AsyncDispatchJob:
    """将派发单统一收口为 ``superseded``，并通过本体契约将 ``delivery_state`` 收敛为 ``failed``。"""
    job_path = dispatch_store_dir() / f"{job.job_id}.json"
    with locked_file(job_path):
        if load_dispatch_job(job_path) is None:
            save_dispatch_job(job)

        persisted = load_dispatch_job(job_path) or job
        cur_delivery = getattr(persisted, "delivery_state", "queued") or "queued"
        if cur_delivery == "delivered":
            return persisted

        sup_by = (superseded_by or persisted.superseded_by or job.superseded_by or "").strip() or None
        err_msg = (
            (reason or "").strip()
            or (f"Superseded by {sup_by}" if sup_by else "")
            or (persisted.error or "").strip()
            or (job.error or "").strip()
            or "Superseded"
        )

        if cur_delivery in ("queued", "delivering"):
            record_callback_delivery_outcome(
                persisted.job_id,
                from_state=cur_delivery,
                to_state="failed",
                reason=err_msg,
                prior_delivery_state=cur_delivery,
                failure_kind="permanent",
            )
            persisted = load_dispatch_job(job_path) or persisted

        persisted.status = "superseded"
        persisted.superseded_by = sup_by
        persisted.delivery_failure_kind = "permanent"
        persisted.next_retry_at = None
        persisted.completed_at = persisted.completed_at or _utc_now()
        persisted.error = err_msg
        save_dispatch_job(persisted)

    if (persisted.caller_session_id or "").strip():
        notify_dispatch_updated(persisted.caller_session_id, job_id=persisted.job_id)

    if close_stale_agy:
        _maybe_terminate_superseded_agy_session(persisted)

    return persisted


def _maybe_terminate_superseded_agy_session(job: AsyncDispatchJob) -> bool:
    """被顶替的旧 ``agy`` 会话若最新回合已完结且未处于活跃工具调用中，经本体服务收口状态。"""
    raw_sid = (job.target_session_id or "").strip()
    if not raw_sid:
        return False
    resolved_sid, _ = _resolve_bound_session_id(raw_sid)
    target_sid = (resolved_sid or raw_sid).strip()

    with contextlib.suppress(Exception):
        from frago.session.service import TERMINAL_STATES, get_default_session_service

        onto_svc = get_default_session_service()
        rec = onto_svc.get_session(target_sid)
        if rec is None and raw_sid != target_sid:
            rec = onto_svc.get_session(raw_sid)
            if rec is not None:
                target_sid = raw_sid

        is_agy = (str(job.agent or "").strip().lower() == "agy") or (
            rec is not None and rec.agent_kernel == "agy"
        )
        if not is_agy or rec is None or rec.lifecycle_state in TERMINAL_STATES:
            return False

        # 若仍有同一目标会话的活跃派发单在跑（如刚入队的续跑新单），禁止提前终结
        for active in list_dispatch_jobs(active_only=True, _reconcile=False):
            if active.job_id == job.job_id:
                continue
            active_raw = (active.target_session_id or "").strip()
            active_resolved, _ = _resolve_bound_session_id(active_raw)
            if active_raw in (raw_sid, target_sid) or (
                active_resolved and active_resolved in (raw_sid, target_sid)
            ):
                return False

        # 确认目标 agy 会话不在忙态 / 工具调用队列中
        with contextlib.suppress(Exception):
            from frago.server.services import workbench_queue

            if workbench_queue.is_session_busy(target_sid):
                return False

        from frago.session.adapters.kernel_adapters import get_kernel_session_adapter

        verdict = get_kernel_session_adapter("agy").probe_turn_completion(target_sid)
        if verdict is None or getattr(verdict, "unknown", False) or not verdict.done:
            return False

        onto_svc.terminate_agent_session(
            session_id=target_sid,
            terminal_status="completed",
            summary=f"Superseded by {job.superseded_by or 'newer_turn'} (latest agy turn done)",
        )
        return True
    return False


def reconcile_superseded_dispatch_jobs() -> list[str]:
    """幂等扫描并自愈存量 ``superseded + queued/delivering`` 派发单与已完结旧 ``agy`` 会话。"""
    reconciled: list[str] = []
    root = dispatch_store_dir()
    for raw_job in _refresh_dispatch_bucket(root):
        if raw_job.status != "superseded":
            continue
        job = _clone_dispatch_job(raw_job)
        cur_delivery = getattr(job, "delivery_state", "queued") or "queued"
        if cur_delivery in ("queued", "delivering"):
            _mark_job_superseded(
                job,
                superseded_by=job.superseded_by,
                reason=job.error or None,
                close_stale_agy=True,
            )
            reconciled.append(job.job_id)
        else:
            _maybe_terminate_superseded_agy_session(job)
    return reconciled


def list_dispatch_jobs(
    *,
    caller_session_id: str | None = None,
    target_session_id: str | None = None,
    active_only: bool = False,
    _reconcile: bool = True,
    readonly: bool = False,
) -> list[AsyncDispatchJob]:
    """按条件检索异步派发任务单（目录尚未建立时零副作用直接返回空列表）。

    ``active_only=True`` 优先命中 ``dispatch_active_index`` 轻量活跃索引实现 O(活跃数)
    零扫盘读取，消除万级历史派发文件扫描瓶颈；索引未初始化或落后于目录时平滑回退增量桶，
    并在非只读模式下自动回写 v2 索引。
    """
    root = dispatch_store_dir_readonly()
    if not root.is_dir():
        return []
    if active_only:
        indexed_jobs = _try_load_active_jobs_from_index(root, reconcile=_reconcile)
        if indexed_jobs is not None:
            source_jobs = indexed_jobs
        else:
            _refresh_dispatch_bucket(root, return_jobs=False)
            key = os.path.abspath(root)
            index_seed_jobs: list[AsyncDispatchJob] = []
            with _DISPATCH_INDEX_LOCK:
                bucket = _DISPATCH_INDEX_BUCKETS.get(key)
                if bucket is None:
                    source_jobs = []
                else:
                    target_names = (
                        bucket.reconcile_names if _reconcile else bucket.active_names
                    )
                    source_jobs = [
                        bucket.entries[name].job
                        for name in sorted(target_names)
                        if name in bucket.entries
                    ]
                    if not readonly:
                        seed_names = bucket.active_names | bucket.reconcile_names
                        index_seed_jobs = [
                            bucket.entries[name].job
                            for name in seed_names
                            if name in bucket.entries
                        ]
            if not readonly:
                _persist_active_dispatches_index_from_jobs(index_seed_jobs)
    elif caller_session_id:
        indexed_caller = _try_load_caller_jobs_from_index(root, caller_session_id)
        if indexed_caller is not None:
            source_jobs = indexed_caller
        else:
            source_jobs = _refresh_dispatch_bucket_for_caller(root, caller_session_id)
    else:
        source_jobs = _refresh_dispatch_bucket(root)
    jobs: list[AsyncDispatchJob] = []
    for raw_job in source_jobs:
        if (
            _reconcile
            and raw_job.status == "superseded"
            and (getattr(raw_job, "delivery_state", "queued") or "queued") in ("queued", "delivering")
        ):
            job = _mark_job_superseded(
                _clone_dispatch_job(raw_job),
                superseded_by=raw_job.superseded_by,
                reason=raw_job.error or None,
                close_stale_agy=True,
            )
        else:
            job = raw_job
        if caller_session_id and job.caller_session_id != caller_session_id:
            continue
        if target_session_id and job.target_session_id != target_session_id:
            continue
        if active_only and job.status not in ("queued", "pending", "running", "delivering"):
            continue
        jobs.append(_clone_dispatch_job(job) if job is raw_job else job)
    return jobs


def list_queued_dispatch_jobs() -> list[AsyncDispatchJob]:
    """列出全部跨会话资源边界排队中的派发单，严格按 ``P2 > P3 > P4`` 与 ``queued_at`` FIFO 排序。"""
    prio_rank = {"P2": 2, "P3": 3, "P4": 4}
    queued = [
        j
        for j in list_dispatch_jobs(active_only=True, _reconcile=False)
        if j.status == "queued"
        and not getattr(j, "execution_completed_at", None)
        and not getattr(j, "superseded_by", None)
    ]
    queued.sort(
        key=lambda j: (
            prio_rank.get(str(getattr(j, "admission_priority", None) or "P2"), 2),
            str(getattr(j, "queued_at", None) or j.created_at or ""),
            j.job_id,
        )
    )
    return queued


def has_pending_async_work(session_id: str) -> bool:
    """判断指定会话是否仍有尚未收口的子异步派发任务（优先命中 O(活跃数) 轻量索引）。"""
    if not session_id:
        return False
    active = list_active_dispatches_for_caller(session_id, readonly=True)
    return len(active) > 0


def resolve_effective_callback_target(
    caller_session_id: str,
    *,
    caller_conv_key: str | None = None,
) -> dict[str, Any]:
    """沿 ``superseded_by`` 链（防环）解析至当前活跃渠道代，返回重定向信息字典。"""
    clean_sid = str(caller_session_id or "").strip()
    fallback = {
        "target_session_id": clean_sid,
        "redirected_from": None,
        "pending_claim": False,
        "conv_key": (str(caller_conv_key or "").strip() or None),
        "slot_key": None,
        "active_generation": None,
        "superseded": False,
    }
    if not clean_sid:
        return fallback
    try:
        from frago.session.service import SessionOntologyService

        return SessionOntologyService().resolve_effective_callback_target(
            clean_sid,
            caller_conv_key=caller_conv_key,
        )
    except Exception:  # noqa: BLE001
        logger.debug(
            "resolve_effective_callback_target failed for caller=%s",
            clean_sid,
            exc_info=True,
        )
        return fallback


def _maybe_redirect_callback_job_locked(job: AsyncDispatchJob) -> tuple[str, bool, bool]:
    """在持锁派发单上解析继任代并按需重定向。

    返回 ``(effective_caller_session_id, pending_claim, changed)``。
    """
    orig_sid = str(job.caller_session_id or "").strip()
    if not orig_sid:
        return "", False, False
    res = resolve_effective_callback_target(
        orig_sid,
        caller_conv_key=getattr(job, "caller_conv_key", None),
    )
    if res.get("pending_claim"):
        return orig_sid, True, False
    target_sid = str(res.get("target_session_id") or orig_sid).strip()
    redirected_from = res.get("redirected_from")
    if redirected_from and target_sid and target_sid != orig_sid:
        if not getattr(job, "redirected_from", None):
            job.redirected_from = str(redirected_from)
        if not getattr(job, "caller_conv_key", None) and res.get("conv_key"):
            job.caller_conv_key = str(res["conv_key"])
        job.caller_session_id = target_sid
        job.wait_disposition = None
        job.unreachable_since = None
        job.unreachable_scan_count = 0
        return target_sid, False, True
    return orig_sid, False, False


def sync_claimed_target_session_id(
    handle_or_old_sid: str,
    claimed_session_id: str,
    *,
    agent_type: str | None = None,
    cwd: str | None = None,
) -> list[str]:
    """当认领型内核（agy / codex / opencode）将预分配把手绑定到真实原生会话 ID 时，
    立即同步更新对应 AsyncDispatchJob 的 target_session_id 并落盘。
    """
    old_sid = (handle_or_old_sid or "").strip()
    new_sid = (claimed_session_id or "").strip()
    if not old_sid or not new_sid or old_sid == new_sid:
        return []
    # 若该 handle 恰好是某渠道对话的 slot_key（G1 裸 conv_key 或 G2+ conv_key#g<N>），
    # 在认领瞬间原子回填 channel_conversations.active_session_id 与旧代 superseded_by。
    with contextlib.suppress(Exception):
        from frago.session.service import (
            SessionOntologyService,
            can_write_ontology_store,
        )

        s_svc = SessionOntologyService()
        if can_write_ontology_store(s_svc):
            base_conv = re.sub(r"#g\d+$", "", old_sid)
            if ":" in base_conv:
                s_svc.bind_claimed_channel_generation(
                    base_conv,
                    old_sid,
                    new_sid,
                    agent_kernel=(agent_type or ""),
                    cwd=(cwd or ""),
                )
    updated_job_ids: list[str] = []
    root = dispatch_store_dir()
    for raw_job in _refresh_dispatch_bucket(root):
        if raw_job.target_session_id != old_sid:
            continue
        job = _clone_dispatch_job(raw_job)
        if new_sid == (job.caller_session_id or "").strip():
            logger.warning(
                "Refusing to bind claimed target_session_id=%s equal to caller_session_id for job %s (handle=%s)",
                new_sid,
                job.job_id,
                old_sid,
            )
            continue
        if not job.launch_handle:
            job.launch_handle = old_sid
        job.target_session_id = new_sid
        job.claimed_at = job.claimed_at or _utc_now()
        job.session_jump_ready = True
        if job.target_name == old_sid:
            job.target_name = new_sid
        save_dispatch_job(job)
        notify_dispatch_updated(job.caller_session_id, job_id=job.job_id)
        updated_job_ids.append(job.job_id)
        with contextlib.suppress(Exception):
            from frago.session.session_origin import record_relation

            record_relation(
                kind="dispatch",
                child_session_id=new_sid,
                parent_session_id=job.caller_session_id,
                agent_type=agent_type or job.agent,
                cwd=cwd or job.cwd,
                prompt_head=job.task_summary,
            )
        if job.employee_id:
            with contextlib.suppress(Exception):
                from frago.employee import get_post, save_post

                rec = get_post(job.employee_id)
                if rec is not None:
                    cleaned = [s for s in rec.active_session_ids if s and s != old_sid]
                    if new_sid not in cleaned:
                        cleaned.append(new_sid)
                    if cleaned != rec.active_session_ids:
                        rec.active_session_ids = cleaned
                        save_post(rec)
    return updated_job_ids


def supersede_active_jobs_for_target(
    target_session_id: str,
    *,
    new_job_id: str,
    caller_session_id: str | None = None,
    supersede_key: str | None = None,
) -> list[str]:
    """当显式要求替代旧派发（如 Worker 续跑或同 ``supersede_key`` 替换）时，将尚未产出结果的旧活跃派发单标记为 superseded。"""
    if not target_session_id:
        return []
    norm_key = (supersede_key or "").strip() or None
    superseded_ids: list[str] = []
    for old_job in list_dispatch_jobs(
        caller_session_id=caller_session_id,
        target_session_id=target_session_id,
        active_only=True,
    ):
        if old_job.job_id == new_job_id:
            continue
        # 产出后保护：目标会话已产出实质结论、正等待/重试回投的派发单严禁被顶替丢弃
        if getattr(old_job, "execution_completed_at", None):
            continue
        if norm_key is not None and (getattr(old_job, "supersede_key", None) or "").strip() != norm_key:
            continue
        _mark_job_superseded(
            old_job,
            superseded_by=new_job_id,
            reason=f"Superseded by {new_job_id}",
        )
        superseded_ids.append(old_job.job_id)
    return superseded_ids


def _current_abort_epoch_for_target(target_session_id: str) -> int:
    """读取目标会话当前的 ``abort_epoch`` 快照（仅人类停止/显式取消才递增）。"""
    clean_sid = str(target_session_id or "").strip()
    if not clean_sid:
        return 0
    with contextlib.suppress(Exception):
        from frago.session.service import get_default_session_service

        rec = get_default_session_service().get_session(clean_sid)
        if rec is not None:
            return max(0, int(getattr(rec, "abort_epoch", 0) or 0))
    return 0


def _can_write_ontology(svc: Any) -> bool:
    from frago.session.store import DEFAULT_SESSION_STORE_PATH

    return (
        svc.store.store_path != DEFAULT_SESSION_STORE_PATH
        or not os.environ.get("PYTEST_CURRENT_TEST")
    )


def _next_turn_seq_for_target(
    target_session_id: str,
    *,
    agent_kernel: str = "claude",
    origin: str = "worker",
    employee_id: str | None = None,
) -> int:
    """Allocate a strictly monotonic ``turn_seq`` for ``target_session_id`` and start turn in ontology."""
    clean_sid = str(target_session_id or "").strip()
    max_seq = 0
    if clean_sid:
        for existing in list_dispatch_jobs(target_session_id=clean_sid, active_only=False):
            max_seq = max(max_seq, int(getattr(existing, "turn_seq", 0) or 0))
        with contextlib.suppress(Exception):
            from frago.session.service import get_default_session_service

            svc = get_default_session_service()
            if _can_write_ontology(svc):
                rec = svc.get_session(clean_sid)
                kernel = rec.agent_kernel if rec is not None else (agent_kernel or "claude")
                orig = rec.origin if rec is not None else (origin or "worker")
                updated = svc.start_turn(clean_sid, agent_kernel_id=kernel, origin=orig)
                if employee_id and not updated.employee_id:
                    from frago.session.store import SessionOntologyRecord

                    svc.store.upsert_relation(
                        SessionOntologyRecord(
                            session_id=clean_sid,
                            agent_kernel=updated.agent_kernel,
                            origin=updated.origin,
                            is_worker=updated.is_worker,
                            relation_kind=updated.relation_kind,
                            employee_id=employee_id,
                        )
                    )
                return max(max_seq + 1, int(updated.turn_seq))
    return max_seq + 1


def _is_resident_interactive_alive(session_id: str) -> bool:
    """Return True if ``session_id`` still has a live interactive tmux/resident shell after turn end."""
    if not session_id:
        return False
    with contextlib.suppress(Exception):
        from frago.agent_driver.tmux_session import tmux_name_for
        from frago.server.services import coreagent_runner, tmux_sessions_service

        if coreagent_runner.running(session_id):
            return True
        if tmux_name_for(session_id) in tmux_sessions_service.open_session_names():
            return True
    return False


def _closeout_dispatch_target(
    job: AsyncDispatchJob,
    *,
    turn_status: str,
    answer_text: str = "",
    error_text: str = "",
    old_target: str | None = None,
) -> None:
    """Close out target worker/employee session in SessionOntologyService immediately after execution."""
    clean_sid = str(job.target_session_id or "").strip()
    if not clean_sid:
        return
    with contextlib.suppress(Exception):
        from frago.session.service import get_default_session_service

        svc = get_default_session_service()
        if not _can_write_ontology(svc):
            return

        norm_status = str(turn_status or "ok").strip().lower()
        target_state: str
        waiting_reason: str | None = None
        summary: str | None = None
        if norm_status == "needs_input":
            target_state = "awaiting_input"
            waiting_reason = "needs_input"
        elif getattr(job, "blocked_reason", None) == "decision_card":
            target_state = "awaiting_input"
            waiting_reason = "pending_decision_card"
        elif norm_status in ("error", "timeout"):
            target_state = "error"
            summary = (
                (error_text or answer_text or f"{job.kind} turn ended with status '{norm_status}'")
                .strip()[:500]
            )
        elif job.kind == "drive_send" or (
            job.kind == "employee" and _is_resident_interactive_alive(clean_sid)
        ):
            target_state = "awaiting_input"
            waiting_reason = "end_turn"
        else:
            target_state = "completed"

        if old_target and old_target.strip() and old_target.strip() != clean_sid:
            old_rec = svc.get_session(old_target.strip())
            if old_rec is not None and old_rec.lifecycle_state in ("running", "queued"):
                old_target_state = "error" if target_state == "error" else "completed"
                svc.complete_turn_if_current(
                    old_target.strip(),
                    turn_seq=int(getattr(job, "turn_seq", 0) or old_rec.turn_seq or 1),
                    target_state=old_target_state,
                    summary=summary if old_target_state == "error" else None,
                )

        default_origin = "worker" if job.kind in ("worker", "employee") else "terminal"
        svc.ensure_managed_session(
            clean_sid,
            agent_kernel_id=job.agent or "claude",
            origin=default_origin,
            initial_state="running",
        )
        if job.employee_id or getattr(job, "caller_employee_id", None):
            with contextlib.suppress(Exception):
                managed = svc.get_session(clean_sid)
                if managed is not None:
                    dirty_meta = False
                    if job.employee_id and not managed.employee_id:
                        managed.employee_id = str(job.employee_id).strip() or None
                        dirty_meta = True
                    caller_emp = str(getattr(job, "caller_employee_id", "") or "").strip()
                    if caller_emp and not managed.extra.get("caller_employee_id"):
                        managed.extra["caller_employee_id"] = caller_emp
                        dirty_meta = True
                    if dirty_meta:
                        svc.store.save(managed)

        svc.complete_turn_if_current(
            clean_sid,
            turn_seq=int(getattr(job, "turn_seq", 0) or 1),
            target_state=target_state,
            waiting_reason=waiting_reason,
            summary=summary,
        )


def is_job_superseded(job: AsyncDispatchJob) -> tuple[bool, str | None]:
    """检查当前派发单是否被显式顶替或遭人类显式中止（与会话全局 ``turn_seq`` 彻底解耦）。

    判定顺序：
    1. 磁盘上已显式标记为 ``superseded`` 或记录了 ``superseded_by`` -> True；
    2. 产出后保护：若已设置 ``execution_completed_at``（已跑完产出结果、仅剩回投）-> False，绝不丢弃已完成结论；
    3. 目标会话的 ``abort_epoch`` 严格大于派发时的快照 -> True（人类停止或显式取消）；
    4. 仅当调用方显式提供了 ``supersede_key`` 时，检查同目标会话、同 ``supersede_key`` 下是否有更新的活跃派发单 -> True。
    正常并发派发与后续常规对话回合（``turn_seq`` 递增）绝不再触发误标 ``superseded``。
    """
    on_disk = load_dispatch_job(job.job_id)
    if on_disk is not None and (on_disk.status == "superseded" or on_disk.superseded_by):
        return True, on_disk.superseded_by
    if getattr(job, "execution_completed_at", None) or (
        on_disk is not None and getattr(on_disk, "execution_completed_at", None)
    ):
        return False, None
    if not job.target_session_id:
        return False, None
    job_epoch = int(getattr(job, "abort_epoch", 0) or 0)
    with contextlib.suppress(Exception):
        from frago.session.service import get_default_session_service

        rec = get_default_session_service().get_session(job.target_session_id)
        if rec is not None and int(getattr(rec, "abort_epoch", 0) or 0) > job_epoch:
            return True, f"abort_epoch:{rec.abort_epoch}"
    key = (getattr(job, "supersede_key", None) or "").strip()
    if key:
        job_rank = (job.created_at, int(getattr(job, "turn_seq", 0) or 0), job.job_id)
        for other in list_dispatch_jobs(
            caller_session_id=job.caller_session_id,
            target_session_id=job.target_session_id,
            active_only=True,
            _reconcile=False,
        ):
            if other.job_id == job.job_id:
                continue
            if (getattr(other, "supersede_key", None) or "").strip() != key:
                continue
            other_rank = (other.created_at, int(getattr(other, "turn_seq", 0) or 0), other.job_id)
            if other_rank > job_rank:
                return True, other.job_id
    return False, None


def resolve_caller_session_id(explicit_caller_sid: str | None = None) -> str | None:
    """解析当前 CLI 命令发起方的会话 ID（跨 5 套 CLI Agent 统一识别）。

    优先级：
    1. 显式传入的 ``--callback-session <sid>``
    2. 环境变量 ``FRAGO_CALLBACK_SESSION_ID``
    3. ``resolve_self()``（覆盖 CLAUDE_CODE_SESSION_ID / ANTIGRAVITY_CONVERSATION_ID /
       CODEX_THREAD_ID / OPENCODE_SESSION_ID / FRAGO_SESSION_ID / FRAGO_LAUNCH_HANDLE）

    注：在 pytest 运行期间，``tests/conftest.py`` 会在每个用例前清空全部已登记的
    宿主身份与控制变量；且除非显式传入 ``explicit_caller_sid``、设置了
    ``FRAGO_CALLBACK_SESSION_ID`` 或 ``FRAGO_TEST_ALLOW_ASYNC_DISPATCH=1``，
    否则默认不读取环境身份。即使开启 ``FRAGO_TEST_ALLOW_ASYNC_DISPATCH=1``，
    也只能读到用例自身显式 ``monkeypatch.setenv`` 注入的值。
    """
    if explicit_caller_sid and explicit_caller_sid.strip():
        resolved, _ = _resolve_bound_session_id(explicit_caller_sid.strip())
        return resolved or explicit_caller_sid.strip()

    env_cb = os.environ.get("FRAGO_CALLBACK_SESSION_ID", "").strip()
    if env_cb:
        resolved, _ = _resolve_bound_session_id(env_cb)
        return resolved or env_cb

    if os.environ.get("PYTEST_CURRENT_TEST") and os.environ.get("FRAGO_TEST_ALLOW_ASYNC_DISPATCH") != "1":
        return None

    found = resolve_self()
    return found.session_id if found is not None else None


def is_employee_caller_session(caller_session_id: str | None) -> tuple[bool, str | None]:
    """判断发起方会话是否绑定了数字员工（Employee），返回 ``(is_employee, employee_id)``。"""
    env_emp = os.environ.get("FRAGO_EMPLOYEE_ID", "").strip()
    if env_emp:
        return True, env_emp
    if not caller_session_id:
        return False, None
    with contextlib.suppress(Exception):
        from frago.employee import resolve_session_employee_id

        emp_id = resolve_session_employee_id(caller_session_id)
        if emp_id:
            return True, emp_id
    return False, None


def _in_synchronous_recipe_context() -> bool:
    """判断当前是否处于 ``frago recipe run`` 或配方沙箱的同步脚本上下文中。"""
    return bool(
        os.environ.get("FRAGO_CURRENT_RUN", "").strip()
        or os.environ.get("FRAGO_EXECUTION_ID", "").strip()
        or os.environ.get("FRAGO_RECIPE_DATA_DIR", "").strip()
    )


def should_dispatch_employee_async(
    caller_session_id: str | None,
    *,
    wait_for_answer: bool = False,
    force_async: bool = False,
    dry_run: bool = False,
    force_spawn: bool = False,
    explicit_caller_sid: str | None = None,
) -> bool:
    """判定 ``frago employee invoke/ask`` 是否走非阻塞异步派发 + 会话流回投。"""
    if dry_run or force_spawn or wait_for_answer:
        return False
    if not caller_session_id:
        return False
    return not (_in_synchronous_recipe_context() and not (force_async or explicit_caller_sid))


def should_dispatch_worker_async(
    caller_session_id: str | None,
    *,
    wait_for_answer: bool = False,
    force_async: bool = False,
    dry_run: bool = False,
    explicit_caller_sid: str | None = None,
    target_session_id: str | None = None,
) -> bool:
    """判定 ``frago agent`` / ``frago agent send`` 是否走非阻塞异步派发 + 会话流回投。

    触发条件：
    - 未指定 ``--wait`` 且非 ``--dry-run``；
    - 存在有效的 ``caller_session_id``（且不等于目标会话自身）；
    - 调用方是数字员工会话（Employee），或显式指定了 ``--async`` / ``--callback-session``。
    """
    if dry_run or wait_for_answer:
        return False
    if not caller_session_id:
        return False
    if target_session_id and caller_session_id == target_session_id:
        return False
    if _in_synchronous_recipe_context() and not (force_async or explicit_caller_sid):
        return False
    if force_async or explicit_caller_sid:
        return True
    is_emp, _ = is_employee_caller_session(caller_session_id)
    return is_emp


def _caller_tenant_snapshot() -> dict[str, str | None]:
    """采集当前父会话的租户信任级与通道实例快照，用于持久化写入 AsyncDispatchJob。"""
    from frago.channel_outbound_guard import snapshot_caller_tenant_context

    return snapshot_caller_tenant_context(os.environ)


def sanitize_child_env(
    base_env: dict[str, str] | None = None,
    *,
    target_session_id: str | None = None,
    target_employee_id: str | None = None,
    clone_depth: int = 0,
    inherited_tenant_trust_tier: str | None = None,
    inherited_channel_instance: str | None = None,
    inherited_channel: str | None = None,
    inherited_conv_key: str | None = None,
    inherited_session_origin: str | None = None,
) -> dict[str, str]:
    """清洗子进程环境，剥离父会话的身份变量，注入子会话自身身份。

    单向收紧红线（PM-RELEASE-20261230-FEISHU-OUTBOUND-UNIFY-1）：
    若父会话或持久化派发单处于受限租户态（``external_client`` / ``unclassified``），
    剥离常规会话身份后必须单向回注租户锁定上下文，严禁子 Worker 脱落隔离态越权发信。
    """
    src_env = dict(base_env if base_env is not None else os.environ)
    env = dict(src_env)
    for k in child_agent_strip_env():
        env.pop(k, None)
    if target_session_id:
        env["FRAGO_SESSION_ID"] = target_session_id
    if target_employee_id and int(clone_depth or 0) >= 1:
        env["FRAGO_EMPLOYEE_ID"] = target_employee_id
        env["FRAGO_AGENT_ROLE"] = "employee_clone"
        env["FRAGO_CLONE_DEPTH"] = str(max(1, int(clone_depth)))
        target_rt = None
        with contextlib.suppress(Exception):
            from frago.employee.service import resolve_employee_role_type

            target_rt = resolve_employee_role_type(target_employee_id)
        env["FRAGO_EMPLOYEE_ROLE_TYPE"] = target_rt or "execution"
    elif target_employee_id:
        env["FRAGO_EMPLOYEE_ID"] = target_employee_id
        env["FRAGO_AGENT_ROLE"] = "employee"
        with contextlib.suppress(Exception):
            from frago.employee.service import resolve_employee_role_type

            target_rt = resolve_employee_role_type(target_employee_id)
            if target_rt:
                env["FRAGO_EMPLOYEE_ROLE_TYPE"] = target_rt
    elif env.get("FRAGO_AGENT_ROLE") in {"employee", "employee_clone"}:
        env.pop("FRAGO_AGENT_ROLE", None)
    env["FRAGO_ASYNC_DISPATCH_CHILD"] = "1"
    from frago.channel_outbound_guard import propagate_locked_tenant_env

    propagate_locked_tenant_env(
        env,
        source_env=src_env,
        inherited_tier=inherited_tenant_trust_tier,
        inherited_channel_instance=inherited_channel_instance,
        inherited_channel=inherited_channel,
        inherited_conv_key=inherited_conv_key,
        inherited_session_origin=inherited_session_origin,
    )
    return env


def format_dispatched_receipt(job: AsyncDispatchJob, *, output_format: str = "text") -> str:
    """生成秒级返回的 ``[dispatched]`` 或资源边界排队 ``[queued]`` 派发回执文本或 JSON。"""
    is_queued = (job.status or "").strip().lower() == "queued"
    if is_queued:
        q_pos = getattr(job, "queue_position", None)
        if q_pos is None:
            with contextlib.suppress(Exception):
                from frago.resource_boundary.admission import compute_queue_position_for_job

                q_pos = compute_queue_position_for_job(job.job_id)
        q_pos_int = int(q_pos) if q_pos is not None else 1
        mem_ratio = getattr(job, "enqueued_memory_ratio", None)
        mem_pct = round(float(mem_ratio) * 100.0, 1) if isinstance(mem_ratio, (int, float)) else 0.0
        prio = str(getattr(job, "admission_priority", None) or "P2")
        q_reason = str(getattr(job, "queue_reason", None) or "resource_boundary_queue")
        if output_format == "json":
            payload: dict[str, Any] = {
                "status": "queued",
                "job_id": job.job_id,
                "kind": job.kind,
                "mode": job.mode,
                "session_id": job.target_session_id,
                "target_session_id": job.target_session_id,
                "caller_session_id": job.caller_session_id,
                "employee_id": job.employee_id,
                "agent": job.agent,
                "cwd": job.cwd,
                "priority": prio,
                "queue_position": q_pos_int,
                "self_memory_pct": mem_pct,
                "queue_reason": q_reason,
                "message": (
                    f"Task smoothly queued by host resource boundary "
                    f"(job_id={job.job_id}, position=#{q_pos_int}, self_mem={mem_pct:.1f}%). "
                    f"Will auto-start when memory/concurrency headroom opens; queue wait does not count toward timeout."
                ),
            }
            if job.kind == "clone":
                payload["clone_session_id"] = job.target_session_id
                payload["depth"] = max(1, int(job.clone_depth or 1))
                if job.clone_label:
                    payload["label"] = job.clone_label
            return json.dumps(payload, ensure_ascii=False, indent=2)

        mode_label = f"employee_{job.mode}" if job.kind in ("employee", "clone") else f"worker_{job.mode}"
        return (
            f"[queued] job_id={job.job_id} mode={mode_label} priority={prio} "
            f"queue_pos={q_pos_int} self_mem_pct={mem_pct:.1f}% "
            f"target_session_id={job.target_session_id} caller_session_id={job.caller_session_id}\n"
            f"status: queued_by_resource_boundary ({q_reason})\n"
            f"callback: 任务已平滑进入全局资源边界等待队列（第 {q_pos_int} 位，当前 Frago 自身内存占比 {mem_pct:.1f}%），"
            f"排队耗时不计入执行超时；水位回落或并发槽位释放后将自动唤醒执行并在完成后回投当前会话（{job.caller_session_id}）。"
            f"请勿重复提交或盲目重试，正常结束当前回合等待回传报文即可。"
        )

    if output_format == "json":
        payload = {
            "status": "dispatched",
            "job_id": job.job_id,
            "kind": job.kind,
            "mode": job.mode,
            "session_id": job.target_session_id,
            "target_session_id": job.target_session_id,
            "caller_session_id": job.caller_session_id,
            "employee_id": job.employee_id,
            "agent": job.agent,
            "cwd": job.cwd,
            "message": (
                f"Task dispatched in background (job_id={job.job_id}, "
                f"target_session_id={job.target_session_id}). "
                f"Final output will be automatically injected into caller session "
                f"{job.caller_session_id} when completed."
            ),
        }
        if job.kind == "clone":
            payload["clone_session_id"] = job.target_session_id
            payload["depth"] = max(1, int(job.clone_depth or 1))
            if job.clone_label:
                payload["label"] = job.clone_label
        return json.dumps(payload, ensure_ascii=False, indent=2)

    if job.kind == "clone":
        depth = max(1, int(job.clone_depth or 1))
        label_part = f" label={job.clone_label}" if job.clone_label else ""
        return (
            f"[dispatched] job_id={job.job_id} mode=employee_{job.mode} "
            f"employee_id={job.employee_id} depth={depth} "
            f"clone_session_id={job.target_session_id} "
            f"caller_session_id={job.caller_session_id}{label_part}\n"
            f"status: running_in_background\n"
            f"callback: 同岗分身 {job.employee_id}（会话 {job.target_session_id}，depth={depth}）已在后台处理，"
            f"最终结论将在完成后自动投递回当前会话（{job.caller_session_id}）的消息流。"
            f"请先向人类简要同步同岗分身派发状态并结束当前回合，等待回传报文唤醒。"
        )

    if job.kind == "employee":
        return (
            f"[dispatched] job_id={job.job_id} mode=employee_{job.mode} "
            f"employee_id={job.employee_id} target_session_id={job.target_session_id} "
            f"caller_session_id={job.caller_session_id}\n"
            f"status: running_in_background\n"
            f"callback: 同侪员工 {job.employee_id}（会话 {job.target_session_id}）已在后台处理，"
            f"最终结论将在完成后自动投递回当前会话（{job.caller_session_id}）的消息流。"
            f"请先向人类简要同步派发状态并结束当前回合，等待回传报文唤醒。"
        )
    return (
        f"[dispatched] job_id={job.job_id} mode=worker_{job.mode} "
        f"worker_session_id={job.target_session_id} caller_session_id={job.caller_session_id}\n"
        f"status: running_in_background\n"
        f"callback: 下属 Worker 会话（{job.target_session_id}）已在后台执行任务书，"
        f"执行结果将在完成后自动投递回当前会话（{job.caller_session_id}）的消息流。"
        f"请先向人类简要同步派发状态并结束当前回合，等待回传报文唤醒。"
    )


#: 回传正文超过此长度即改为「摘要 + 查全指引」，避免把整篇长报告灌进父会话上下文。
_CALLBACK_BODY_MAX_CHARS = 600
#: 截断时保留的前段字数（核心结论通常开篇即出，尾部多为铺陈与附录）。
_CALLBACK_BODY_HEAD_CHARS = 420


def summarize_callback_body(
    body: str,
    target_session_id: str,
    *,
    report_file: str | None = None,
    total_chars: int | None = None,
) -> str:
    """把回传正文压成「前段核心内容 + 省略字数提示 + 查全指引」。

    短正文（不超过 ``_CALLBACK_BODY_MAX_CHARS``）原样返回，不丢任何信息；超长正文保留前段
    ``_CALLBACK_BODY_HEAD_CHARS`` 字，并明确告知省略了多少字、到哪里取全文。截断只作用于正文，
    不影响 ``<frago-async-callback>`` 的属性行与小节标题，因此前端解析器不受影响。
    """
    if len(body) <= _CALLBACK_BODY_MAX_CHARS:
        return body
    head = body[:_CALLBACK_BODY_HEAD_CHARS].rstrip()
    omitted = len(body) - len(head)
    # 前段若正好切在 ``` 代码围栏中间，补一个闭合围栏：否则 Markdown 会把省略提示与查全指引
    # 一并当成代码块内容吞掉，父会话反而看不到「去哪里取全文」。
    if head.count("```") % 2 == 1:
        head = f"{head}\n```"
    effective_total = total_chars if total_chars is not None else len(body)
    if report_file:
        return (
            f"{head}\n\n"
            f"……（正文过长，此处省略 {omitted} 字，总计 {effective_total} 字。"
            f"完整内容已写入落盘的交付报告 `{report_file}`；"
            f"也可使用 `frago session read {target_session_id}` 分页无损读取，"
            f"或 `frago session ask {target_session_id} 「要提取的问题」` 查询目标会话。）"
        )
    return (
        f"{head}\n\n"
        f"……（正文过长，此处省略 {omitted} 字，总计 {effective_total} 字。完整内容请用 "
        f"`frago session read {target_session_id}` 分页无损读取，"
        f"或 `frago session ask {target_session_id} 「要提取的问题」` 读取目标会话，"
        f"或直接查阅该会话落盘的交付报告。）"
    )


def _detect_target_decision_card(
    session_id: str,
    *,
    output_text: str = "",
) -> dict[str, Any] | None:
    """检测目标会话当前是否停在未作答的人类决策卡，并返回卡片详情（#134）。

    优先从目标会话转录记录（``record_reader`` + ``records_have_unanswered_interactive_card``）
    做权威判定；若转录尚不可读但本轮 ``output_text`` 直接包含决策卡区块，则降级解析 ``output_text``。
    """
    from frago.decision_inbox.card_parser import (
        extract_decision_card_detail,
        records_have_unanswered_interactive_card,
    )

    resolved_sid = _canonical_target_session_id(session_id)
    records: Sequence[Any] = ()
    if resolved_sid:
        with contextlib.suppress(Exception):
            from frago.session import record_reader

            try:
                records = record_reader.read_records(resolved_sid, tail=True, limit=200) or ()
            except TypeError:
                records = record_reader.read_records(resolved_sid) or ()

    if records:
        if not records_have_unanswered_interactive_card(records):
            return None
        for rec in reversed(records):
            kind = getattr(rec, "kind", None) if not isinstance(rec, dict) else rec.get("kind")
            payload = (
                getattr(rec, "payload", None) if not isinstance(rec, dict) else rec.get("payload")
            )
            if not isinstance(payload, dict):
                continue
            text = ""
            if kind == "agent.say":
                text = str(payload.get("text") or "")
            elif kind == "tool.result":
                text = str(
                    payload.get("body")
                    or payload.get("output")
                    or payload.get("content")
                    or payload.get("result")
                    or ""
                )
            if text:
                detail = extract_decision_card_detail(text)
                if detail is not None:
                    return detail
        return {
            "action_type": "single-choice",
            "question": "目标会话存在未作答的人类决策卡",
            "options": [],
            "recommended": None,
        }

    if output_text and output_text.strip():
        return extract_decision_card_detail(output_text)
    return None


def _format_decision_card_blocked_hint(
    target_session_id: str,
    card: Mapping[str, Any],
    *,
    employee_id: str | None = None,
) -> str:
    """拼装清晰的「被决策卡阻塞」卡点提示与跳转上下文（#134）。"""
    question = " ".join(str(card.get("question") or "").split())[:160]
    raw_opts = card.get("options") or []
    opt_labels: list[str] = []
    for opt in raw_opts:
        if isinstance(opt, dict):
            key = str(opt.get("key") or "").strip()
            label = str(opt.get("label") or "").strip()
            if key and label and label != key:
                opt_labels.append(f"{key}:{label}")
            elif label or key:
                opt_labels.append(label or key)
        elif isinstance(opt, str) and opt.strip():
            opt_labels.append(opt.strip())
    emp_tag = f"（@{employee_id}）" if employee_id else ""
    q_part = f"：「{question}」" if question else ""
    opt_part = f"（选项：{' / '.join(opt_labels[:5])}）" if opt_labels else ""
    return (
        f"目标会话 `{target_session_id}`{emp_tag} 正停在决策卡等待人类拍板{q_part}{opt_part}；"
        "请提示人类前往该会话完成决策卡选择后再继续推进。"
    )


def _mark_job_blocked_by_decision_card(
    job: AsyncDispatchJob,
    card: Mapping[str, Any],
) -> str:
    """在派发单与目标会话本体中显式登记「被决策卡阻塞」卡点状态（#134）。"""
    hint = _format_decision_card_blocked_hint(
        job.target_session_id,
        card,
        employee_id=job.employee_id,
    )
    job.blocked_reason = "decision_card"
    job.blocked_hint = hint
    job.wait_disposition = "blocked_by_card"
    with contextlib.suppress(Exception):
        if (dispatch_store_dir_readonly() / f"{job.job_id}.json").is_file():
            save_dispatch_job(job)
            notify_dispatch_updated(job.caller_session_id, job_id=job.job_id)
    with contextlib.suppress(Exception):
        from frago.session.service import get_default_session_service

        svc = get_default_session_service()
        clean_sid = str(job.target_session_id or "").strip()
        if clean_sid and _can_write_ontology(svc):
            svc.ensure_managed_session(
                clean_sid,
                agent_kernel_id=job.agent or "claude",
                origin="worker" if job.kind == "worker" else "terminal",
                initial_state="running",
            )
            svc.complete_turn_if_current(
                clean_sid,
                turn_seq=int(getattr(job, "turn_seq", 0) or 1),
                target_state="awaiting_input",
                waiting_reason="pending_decision_card",
                summary=hint[:500],
            )
    return hint


def _snapshot_caller_audience(explicit: str | None = None) -> str:
    """Snapshot caller's `ReportingAudienceState` at dispatch time for callback wording."""
    from frago.ontology.runtime import derive_reporting_audience_state

    return derive_reporting_audience_state(explicit_audience=explicit)


def _callback_closing_instructions(
    job: AsyncDispatchJob,
    *,
    kind: str,
) -> tuple[str, str]:
    """Return `(receiver_audience, closing_instruction_block)` for `<frago-async-callback>`."""
    from frago.ontology.runtime import (
        ReportingAudienceState,
        resolve_callback_receiver_audience,
    )

    audience = resolve_callback_receiver_audience(getattr(job, "caller_audience", None))
    if audience == ReportingAudienceState.INTERNAL_COLLAB.value:
        if kind == "clone":
            return (
                audience,
                "当前为内部协同环节，免强求对人汇报腔，直接把可核验事实、结论与交接项回传上游调用方。\n"
                f"如需对该分身补充返工，可使用 `frago employee clone --resume {job.target_session_id} ...` 续跑。\n",
            )
        if kind == "worker":
            return (
                audience,
                "当前为内部协同环节，免强求对人汇报腔，直接把可核验事实、结论与交接项回传上游调用方。\n"
                f"如需补充验证，可继续向该 Worker（`frago agent --resume {job.target_session_id} ...`）追派任务书。\n",
            )
        return (
            audience,
            "当前为内部协同环节，免强求对人汇报腔，直接把可核验事实、结论与交接项回传上游调用方。\n",
        )

    if audience == ReportingAudienceState.HUMAN_BRIEF.value:
        tail = "本轮为无人值守定时简报，整合后按本岗对人汇报语言收口，禁调 `frago app ask`。\n"
    elif audience == ReportingAudienceState.EXTERNAL_CLIENT.value:
        tail = "面向外部客户交付，隔离红线高于一切通用汇报规范，剥离全部内部路径、工具与同侪痕迹后收口。\n"
    else:
        tail = ""

    if kind == "clone":
        if audience == ReportingAudienceState.HUMAN_BRIEF.value:
            line1 = (
                "1. 若结论清晰完整，请整合后按本岗对人汇报语言统一收口；"
                "本轮为无人值守定时简报，禁调 `frago app ask`。\n"
            )
        elif audience == ReportingAudienceState.EXTERNAL_CLIENT.value:
            line1 = (
                "1. 若结论清晰完整，请剥离全部内部路径、工具与同侪痕迹"
                "（隔离红线高于通用汇报规范），按对外交付口径统一收口。\n"
            )
        else:
            line1 = "1. 若结论清晰完整，请整合后按本岗对人汇报语言向人类统一收口；\n"
        return (
            audience,
            "请基于上述同岗分身回传结果汇总验货：\n"
            f"{line1}"
            f"2. 若需对该分身补充返工，可使用 `frago employee clone --resume {job.target_session_id} ...` 续跑。\n",
        )
    if kind == "employee":
        return (
            audience,
            "请基于上述同侪员工回传结论，结合你掌握的领域背景与事务围栏进行复核：\n"
            "若结论已向人类汇报且内容一致，仅需一句话确认收口，严禁全文复述；"
            f"否则请精炼提炼要点并按本岗对人汇报语言向人类给出最终结果与决策建议。\n{tail}",
        )
    return (
        audience,
        "请作为管理者（Employee）结合领域知识与执行准则审核上述 Worker 产出：\n"
        "1. 若结论已向人类汇报且内容一致，仅需一句话确认收口，严禁全文复述；"
        f"否则请精炼提炼要点并按本岗对人汇报语言向人类给出最终结果与决策建议；\n{tail}"
        f"2. 若发现遗漏或需补充验证，可继续向该 Worker（`frago agent --resume {job.target_session_id} ...`）追派任务书。\n",
    )


def format_callback_prompt(job: AsyncDispatchJob) -> str:
    """将子任务（同侪员工或下属 Worker）的最终产出封装为回投给父会话的结构化报文。"""
    status_label = "completed" if job.exit_code == 0 and job.status != "failed" else "failed"
    is_card_blocked = getattr(job, "blocked_reason", None) == "decision_card"
    blocked_attr = ' blocked="decision_card"' if is_card_blocked else ""
    redir_from = str(getattr(job, "redirected_from", None) or "").replace('"', "'").strip()
    redirected_attr = f' redirected_from="{redir_from}"' if redir_from else ""
    redirected_line = (
        f"- 回调重定向：原发起会话 `{redir_from}` 已衔接至当前活跃代\n"
        if redir_from
        else ""
    )
    blocked_lines = ""
    if is_card_blocked:
        hint_text = (getattr(job, "blocked_hint", None) or "").strip()
        blocked_lines = "- 卡点状态：被决策卡阻塞（等待人类拍板）\n"
        if hint_text:
            blocked_lines += f"- 阻塞提示：{hint_text}\n"
    body = (job.output or "").strip()
    if not body and job.error:
        body = f"[执行异常] {job.error.strip()}"
    if not body:
        body = "（目标会话已完成回合，未捕获到额外文本输出，请按需核查目标会话记录。）"
    total_chars = job.report_total_chars if job.report_total_chars is not None else len(body)
    body = summarize_callback_body(
        body,
        job.target_session_id,
        report_file=job.report_file,
        total_chars=total_chars,
    )
    report_line = ""
    if job.report_file:
        report_line = (
            f"- 交付报告：`{job.report_file}`（总计 {total_chars} 字，"
            f"分页读取：`frago session read {job.target_session_id}`）\n"
        )

    if job.kind == "clone":
        mode_zh = "分身续跑 (clone_resume)" if job.mode == "clone_resume" else "分身并发 (clone)"
        depth = max(1, int(job.clone_depth or 1))
        label_line = f"- 分身标签：{job.clone_label}\n" if job.clone_label else ""
        safe_label = (job.clone_label or "").replace('"', "'").strip()
        safe_cwd = (job.cwd or "").replace('"', "'").strip()
        safe_report = (job.report_file or "").replace('"', "'").strip()
        extra_attrs = ""
        if safe_label:
            extra_attrs += f' clone_label="{safe_label}"'
        if safe_cwd:
            extra_attrs += f' cwd="{safe_cwd}"'
        if safe_report:
            extra_attrs += f' report_file="{safe_report}"'
        recv_audience, closing_text = _callback_closing_instructions(job, kind="clone")
        return (
            f"<frago-async-callback kind=\"clone\" mode=\"{job.mode}\" "
            f"job_id=\"{job.job_id}\" employee_id=\"{job.employee_id or ''}\" "
            f"session_id=\"{job.target_session_id}\" clone_depth=\"{depth}\"{extra_attrs}{blocked_attr}{redirected_attr} "
            f"status=\"{status_label}\" caller_audience=\"{recv_audience}\">\n"
            f"【同岗分身异步回传】来自 `{job.employee_id}` 的 1 层同岗分身（会话 `{job.target_session_id}`，模式：{mode_zh}）\n"
            f"- 派发单号：`{job.job_id}`\n"
            f"{redirected_line}"
            f"{label_line}"
            f"- 分派子任务：{job.task_summary}\n"
            f"- 执行状态：`{status_label}` (exit_code={job.exit_code})\n"
            f"{blocked_lines}"
            f"{report_line}\n"
            f"### 同岗分身交付结果\n"
            f"{body}\n\n"
            f"---\n"
            f"{closing_text}"
            f"</frago-async-callback>"
        )

    if job.kind == "employee":
        mode_zh = "任务移交 (invoke)" if job.mode == "invoke" else "协查提问 (ask)"
        recv_audience, closing_text = _callback_closing_instructions(job, kind="employee")
        return (
            f"<frago-async-callback kind=\"employee\" mode=\"{job.mode}\" "
            f"job_id=\"{job.job_id}\" employee_id=\"{job.employee_id or ''}\" "
            f"session_id=\"{job.target_session_id}\"{blocked_attr}{redirected_attr} "
            f"status=\"{status_label}\" caller_audience=\"{recv_audience}\">\n"
            f"【同侪员工异步回传】来自 `{job.employee_id}`（会话 `{job.target_session_id}`，模式：{mode_zh}）\n"
            f"- 派发单号：`{job.job_id}`\n"
            f"{redirected_line}"
            f"- 原始诉求：{job.task_summary}\n"
            f"- 执行状态：`{status_label}` (exit_code={job.exit_code})\n"
            f"{blocked_lines}"
            f"{report_line}\n"
            f"### 同侪员工返回结论\n"
            f"{body}\n\n"
            f"---\n"
            f"{closing_text}"
            f"</frago-async-callback>"
        )

    mode_zh = {
        "new": "新建 Worker 执行",
        "resume": "复用已有 Worker 续跑",
        "send": "驱动已有 Worker 会话",
    }.get(job.mode, job.mode)
    recv_audience, closing_text = _callback_closing_instructions(job, kind="worker")
    return (
        f"<frago-async-callback kind=\"worker\" mode=\"{job.mode}\" "
        f"job_id=\"{job.job_id}\" worker_session_id=\"{job.target_session_id}\"{blocked_attr}{redirected_attr} "
        f"status=\"{status_label}\" caller_audience=\"{recv_audience}\">\n"
        f"【下属 Worker 异步回传】来自 Worker 会话 `{job.target_session_id}`（模式：{mode_zh}，内核：`{job.agent}`）\n"
        f"- 派发单号：`{job.job_id}`\n"
        f"{redirected_line}"
        f"- 任务摘要：{job.task_summary}\n"
        f"- 执行状态：`{status_label}` (exit_code={job.exit_code})\n"
        f"{blocked_lines}"
        f"{report_line}\n"
        f"### Worker 交付结果\n"
        f"{body}\n\n"
        f"---\n"
        f"{closing_text}"
        f"</frago-async-callback>"
    )


def _format_compact_callback_item(
    job: AsyncDispatchJob,
    *,
    body_limit: int = 160,
    summary_limit: int = 100,
) -> str:
    """将单条派发单压成保留结构化元数据的紧凑 ``<frago-async-callback>`` 摘要。"""
    status_label = "completed" if job.exit_code == 0 and job.status != "failed" else "failed"
    is_card_blocked = getattr(job, "blocked_reason", None) == "decision_card"
    blocked_attr = ' blocked="decision_card"' if is_card_blocked else ""
    redir_from = str(getattr(job, "redirected_from", None) or "").replace('"', "'").strip()
    redirected_attr = f' redirected_from="{redir_from}"' if redir_from else ""
    redirected_line = f"- 重定向：原 `{redir_from}` → 当前活跃代\n" if redir_from else ""
    blocked_line = ""
    if is_card_blocked:
        hint_compact = " ".join((getattr(job, "blocked_hint", None) or "").split())[:160]
        blocked_line = f"- 卡点：被决策卡阻塞（{hint_compact or '等待人类拍板'}）\n"
    summary = " ".join((job.task_summary or "").split())
    if len(summary) > summary_limit:
        summary = summary[: max(1, summary_limit - 1)] + "…"
    body = " ".join((job.output or job.error or "").split())
    snippet_line = ""
    if body and body_limit > 0:
        snippet = body[:body_limit].rstrip()
        if len(body) > body_limit:
            snippet += "…"
        snippet_line = f"- 摘要：{snippet}\n"
    report_ref = (
        f"`{job.report_file}`（或 `frago session read {job.target_session_id}`）"
        if job.report_file
        else f"`frago session read {job.target_session_id}`"
    )
    if job.kind == "clone":
        depth = max(1, int(job.clone_depth or 1))
        safe_label = (job.clone_label or "").replace('"', "'").strip()
        safe_cwd = (job.cwd or "").replace('"', "'").strip()
        safe_report = (job.report_file or "").replace('"', "'").strip()
        extra_attrs = ""
        if safe_label:
            extra_attrs += f' clone_label="{safe_label}"'
        if safe_cwd:
            extra_attrs += f' cwd="{safe_cwd}"'
        if safe_report:
            extra_attrs += f' report_file="{safe_report}"'
        attrs = (
            f'kind="clone" mode="{job.mode}" job_id="{job.job_id}" '
            f'employee_id="{job.employee_id or ""}" session_id="{job.target_session_id}" '
            f'clone_depth="{depth}"{extra_attrs}{blocked_attr} status="{status_label}"'
        )
        source_desc = f"同岗分身 `{job.employee_id or job.target_session_id}`"
    elif job.kind == "employee":
        attrs = (
            f'kind="employee" mode="{job.mode}" job_id="{job.job_id}" '
            f'employee_id="{job.employee_id or ""}" session_id="{job.target_session_id}"'
            f'{blocked_attr} status="{status_label}"'
        )
        source_desc = f"同侪 `{job.employee_id or job.target_session_id}`"
    else:
        attrs = (
            f'kind="worker" mode="{job.mode}" job_id="{job.job_id}" '
            f'worker_session_id="{job.target_session_id}"{blocked_attr} status="{status_label}"'
        )
        source_desc = f"Worker `{job.target_session_id}`"
    return (
        f"<frago-async-callback {attrs}{redirected_attr}>\n"
        f"- 来源：{source_desc} | 派发单号：`{job.job_id}` | 状态：`{status_label}` (exit_code={job.exit_code})\n"
        f"{redirected_line}"
        f"- 诉求：{summary}\n"
        f"{blocked_line}"
        f"{snippet_line}"
        f"- 完整交付：{report_ref}\n"
        f"</frago-async-callback>"
    )


def format_callback_batch_prompt(
    jobs: Sequence[AsyncDispatchJob],
    *,
    delivery: str = "idle-batch",
    max_chars: int | None = None,
) -> str:
    """将一批就绪的 ``CallbackInbox`` 回执合并组装为带优先级隔离信封的批量投递报文。

    当 ``max_chars`` 给定（如 ``TurnSubmit`` 搭便车 ``<= 5500`` 字符上限）时，按结构化降级阶梯
    压缩正文，始终保留 ``job_id``、``report_file`` 与合法闭合标签 ``</frago-async-callbacks>``，
    绝不粗暴切片破坏 XML/隔离标签。
    """
    job_list = list(jobs)
    if not job_list:
        return ""
    count = len(job_list)
    open_tag = (
        f'<frago-async-callbacks count="{count}" delivery="{delivery}" '
        f'priority="background-after-human">'
    )
    close_tag = "</frago-async-callbacks>"
    if delivery == "turn-submit-hitchhike":
        header = (
            "【优先主线声明】主人的本轮当前请求是唯一最高优先级主线；请先直接、完整回应主人本轮请求。\n"
            "以下是在此之前由后台完成的异步派发回执，仅作附带参考信息；"
            "严禁让后台回执劫持你当前回应主人主线的议程（除非主人本轮正好在询问该任务）。"
        )
    else:
        header = (
            f"【后台异步派发回执汇总】以下 {count} 项后台异步任务已完成且当前会话处于空闲安全窗口，"
            "请结合领域上下文复核关键结论并按需向人类汇报。"
        )

    def _wrap(items: Sequence[str], *, footer: str = "") -> str:
        body_parts = [open_tag, header, *items]
        if footer:
            body_parts.append(footer)
        body_parts.append(close_tag)
        return "\n\n".join(body_parts)

    full_items = [format_callback_prompt(j) for j in job_list]
    full_text = _wrap(full_items)
    if max_chars is None or len(full_text) <= max_chars:
        return full_text

    # 结构化逐级降级：优先缩减单条正文片段，保留全部 job_id 与 report_file；仍超限时再按条数省略尾项
    for body_limit in (180, 80, 0):
        compact_items = [
            _format_compact_callback_item(j, body_limit=body_limit, summary_limit=80)
            for j in job_list
        ]
        candidate = _wrap(compact_items)
        if len(candidate) <= max_chars:
            return candidate

    # 极端多条并发时保留尽可能多的完整元数据条目，并显式标出省略数，保证闭合标签完整
    kept: list[str] = []
    for idx, job in enumerate(job_list):
        item = _format_compact_callback_item(job, body_limit=0, summary_limit=48)
        remaining = count - (idx + 1)
        footer = (
            f"（因上下文预算上限，其余 {remaining} 条回执已省略详情；"
            "请查阅 `~/.frago/sessions/async_dispatches/` 或按 `job_id` / `frago session read` 取全。）"
            if remaining > 0
            else ""
        )
        trial = _wrap([*kept, item], footer=footer)
        if len(trial) <= max_chars:
            kept.append(item)
        else:
            break

    if not kept:
        kept.append(_format_compact_callback_item(job_list[0], body_limit=0, summary_limit=24))
    omitted_count = max(0, count - len(kept))
    final_footer = (
        f"（因上下文预算上限，其余 {omitted_count} 条回执已省略详情；"
        "请查阅 `~/.frago/sessions/async_dispatches/`。）"
        if omitted_count > 0
        else ""
    )
    res = _wrap(kept, footer=final_footer)
    if len(res) <= max_chars:
        return res
    # 最极端窄预算兜底（如测试传入极小 max_chars）：输出纯索引行并严保闭合标签
    min_lines = "\n".join(
        f"- job_id={j.job_id} status={'completed' if j.exit_code == 0 else 'failed'} report={j.report_file or '-'}"
        for j in job_list[:3]
    )
    overhead = len(open_tag) + len(close_tag) + 4
    budget = max(0, max_chars - overhead)
    trimmed_lines = min_lines[:budget].rstrip()
    return f"{open_tag}\n{trimmed_lines}\n{close_tag}"


def _extract_latest_assistant_output(session_id: str) -> str | None:
    """从目标会话的记录中提取最新一条实质性 assistant 文本（排除纯 [dispatched] 过渡回执）。"""
    return extract_latest_substantive_assistant_output(session_id)


def wait_for_pending_child_dispatches(
    target_session_id: str,
    *,
    timeout_s: float = 1800.0,
    poll_interval_s: float = 0.5,
    job: AsyncDispatchJob | None = None,
) -> str | None:
    """若目标会话在执行过程中又发起了子异步派发（如 Employee B -> Worker W），
    等待所有子派发完成回投且目标会话自身回合再次收口后，返回其最新结论。

    若目标会话停在未作答的人类决策卡导致队列被 ``pending_decision_card`` 阻断，
    立即登记「被决策卡阻塞」卡点提示并提前退出空等，避免永久滞留运行中（#134）。
    """
    bound_sid = _resolve_bound_session_id(target_session_id)[0]
    if bound_sid:
        target_session_id = bound_sid
    if not has_pending_async_work(target_session_id) and not list_dispatch_jobs(
        caller_session_id=target_session_id, active_only=False
    ):
        return None

    from frago.server.services import workbench_queue

    deadline = time.monotonic() + max(timeout_s, 10.0)
    idle_streak = 0
    while time.monotonic() < deadline:
        pending_children = has_pending_async_work(target_session_id)
        queued_items = False
        with contextlib.suppress(Exception):
            queued_items = len(workbench_queue.list_queue(target_session_id)) > 0 or bool(
                list_callback_inbox_jobs(target_session_id, states=("queued", "delivering"))
            )
        busy = False
        with contextlib.suppress(Exception):
            busy = workbench_queue.is_session_busy(target_session_id)
        if not pending_children and not busy:
            card = _detect_target_decision_card(target_session_id)
            if card is not None:
                if job is not None:
                    _mark_job_blocked_by_decision_card(job, card)
                    with contextlib.suppress(Exception):
                        save_dispatch_job(job)
                logger.info(
                    "Target session %s is blocked on an unanswered human decision card; "
                    "exiting cascade wait to surface blocker to caller",
                    target_session_id,
                )
                break
        if not pending_children and not queued_items and not busy:
            idle_streak += 1
            if idle_streak >= 2:
                break
        else:
            idle_streak = 0
        time.sleep(poll_interval_s)

    # 提取最新 assistant 文本；若会话记录尚未刷新，也汇总子派发任务单的产出兜底
    latest_text = _extract_latest_assistant_output(target_session_id)
    if latest_text:
        return latest_text

    child_jobs = list_dispatch_jobs(caller_session_id=target_session_id, active_only=False)
    child_outputs = [
        j.output.strip()
        for j in child_jobs
        if j.output and j.output.strip()
    ]
    if child_outputs:
        return "\n\n".join(child_outputs)
    return None


def _local_server_wakeup_port() -> int | None:
    """若本机常驻 ``frago server`` 正在运行且当前处于外部子进程（非测试隔离桩），返回服务端口。"""
    from frago.server.services import workbench_queue

    if workbench_queue.is_server_process():
        return None
    if getattr(workbench_queue, "_sender_override", None) is not None:
        return None
    if os.environ.get("FRAGO_ASYNC_DISPATCH_NO_SERVER") == "1":
        return None
    if "PYTEST_CURRENT_TEST" in os.environ and os.environ.get("FRAGO_ASYNC_DISPATCH_ALLOW_SERVER") != "1":
        return None
    try:
        from frago.server.daemon import get_server_port, is_server_running

        running, _pid = is_server_running()
        if running:
            return get_server_port()
    except Exception:
        pass
    return None


def _poke_server_callback_drain(port: int, session_id: str) -> dict[str, Any] | None:
    """唤醒常驻 ``frago server`` 在其自身进程上下文内安全消费 ``CallbackInbox``。"""
    import urllib.parse
    import urllib.request

    url = (
        f"http://127.0.0.1:{port}/api/workbench/sessions/"
        f"{urllib.parse.quote(session_id, safe='')}/callback-inbox/drain"
    )
    req = urllib.request.Request(url, data=b"", method="POST")
    try:
        with urllib.request.urlopen(req, timeout=35.0) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            data = json.loads(raw)
            return data if isinstance(data, dict) else None
    except Exception:
        return None


def _is_disk_job_superseded(disk_job: AsyncDispatchJob | None) -> bool:
    """判断磁盘上的派发单是否已被标记为作废（``superseded`` / ``cancelled`` 或已写入 ``superseded_by``）。"""
    return disk_job is not None and (
        disk_job.status in ("superseded", "cancelled") or bool(disk_job.superseded_by)
    )


def _is_terminated_schedule_caller(caller_session_id: str) -> bool:
    """检查调用方是否为已终态收口的定时任务父会话（防止超时后被失败回执僵尸唤醒）。"""
    if not caller_session_id:
        return False
    with contextlib.suppress(Exception):
        from frago.session.service import TERMINAL_STATES, get_default_session_service

        onto_svc = get_default_session_service()
        rec = onto_svc.get_session(caller_session_id)
        if rec is None:
            resolved_sid, _ = _resolve_bound_session_id(caller_session_id)
            if resolved_sid and resolved_sid != caller_session_id:
                rec = onto_svc.get_session(resolved_sid)
        if (
            rec is not None
            and getattr(rec, "origin", None) == "schedule"
            and getattr(rec, "lifecycle_state", None) in TERMINAL_STATES
        ):
            return True
    return False


def deliver_callback_to_session(
    caller_session_id: str,
    callback_prompt: str,
    *,
    job_id: str | None = None,
    cwd_hint: str | None = None,
    max_wait_s: float = 1800.0,  # noqa: ARG001 — 保留入参兼容旧签名；Option A 不再阻塞等待
    poll_interval_s: float = 0.5,  # noqa: ARG001
) -> bool:
    """非阻塞将完成回执挂入 ``CallbackInbox`` 并尝试立即空闲投递（绝不写入 ``workbench-queue.json``）。"""
    if not caller_session_id or not callback_prompt.strip():
        return False

    # WP-2: 沿 superseded_by 链自动重定向至当前活跃代，并注入 redirected_from。
    orig_caller = str(caller_session_id).strip()
    redir = resolve_effective_callback_target(orig_caller)
    if redir.get("pending_claim"):
        logger.info(
            "[async_dispatch] callback target pending claim for %s (slot=%s); deferring delivery",
            orig_caller,
            redir.get("slot_key"),
        )
        return False
    if redir.get("redirected_from") and redir.get("target_session_id"):
        new_caller = str(redir["target_session_id"]).strip()
        if new_caller and new_caller != orig_caller:
            caller_session_id = new_caller
            if (
                f'redirected_from="{orig_caller}"' not in callback_prompt
                and "<frago-async-callback " in callback_prompt
            ):
                callback_prompt = callback_prompt.replace(
                    "<frago-async-callback ",
                    f'<frago-async-callback redirected_from="{orig_caller}" ',
                    1,
                )

    if _callback_sender_override is not None:
        return bool(_callback_sender_override(caller_session_id, callback_prompt, cwd_hint))

    jid = job_id
    if not jid and isinstance(callback_prompt, str):
        m = re.search(r'<frago-async-callback[^>]*job_id="([^"]+)"', callback_prompt)
        if m:
            jid = m.group(1)

    try:
        from frago.server.services import callback_inbox_dispatcher, workbench_queue
    except ImportError as imp_exc:
        if jid:
            imp_job_path = dispatch_store_dir() / f"{jid}.json"
            with locked_file(imp_job_path):
                imp_job = load_dispatch_job(imp_job_path)
                if imp_job is not None and imp_job.status == "delivering":
                    imp_job.status = "running"
                    save_dispatch_job(imp_job)
        _item_id, already_delivered = _lightweight_enqueue_callback(
            caller_session_id,
            prompt=callback_prompt,
            job_id=jid,
            cwd=cwd_hint,
        )
        register_active_callback_caller(caller_session_id)
        if already_delivered:
            return True
        port = _lightweight_local_server_port()
        if port is not None:
            outcome = _poke_server_callback_drain(port, caller_session_id)
            if isinstance(outcome, dict) and outcome.get("delivered"):
                delivered_ids = outcome.get("delivered_job_ids") or []
                if jid and jid in delivered_ids:
                    return True
                delivered_item = outcome.get("item")
                if isinstance(delivered_item, dict) and (
                    (_item_id and delivered_item.get("id") == _item_id)
                    or (jid and delivered_item.get("job_id") == jid)
                ):
                    return True
            receipt = _lightweight_read_queue_receipt(caller_session_id)
            if (_item_id and _item_id in (receipt.get("delivered_items") or [])) or (
                jid and jid in (receipt.get("delivered_job_ids") or [])
            ):
                return True
        raise TransientCallbackDeliveryError(
            f"workbench_queue import failed ({imp_exc}); callback persisted to disk queue for patrol"
        ) from imp_exc

    if _is_terminated_schedule_caller(caller_session_id):
        logger.info(
            "[async_dispatch] skip callback delivery to terminated schedule caller %s (job_id=%s)",
            caller_session_id,
            jid,
        )
        return False

    job: AsyncDispatchJob | None = None
    if jid:
        job_disk_path = dispatch_store_dir() / f"{jid}.json"
        with locked_file(job_disk_path):
            job = load_dispatch_job(job_disk_path)
            if job is not None:
                if _is_disk_job_superseded(job):
                    return False
                if (job.delivery_state or "").strip().lower() == "delivered":
                    return True
                eff_sid, pending_claim, redirected = _maybe_redirect_callback_job_locked(job)
                if pending_claim:
                    return False
                dirty = redirected
                if redirected:
                    caller_session_id = eff_sid
                if job.status in ("pending", "running"):
                    job.status = "delivering"
                    dirty = True
                if not job.worker_finished_at:
                    job.worker_finished_at = _utc_now()
                    dirty = True
                if not job.delivery_state:
                    job.delivery_state = "queued"
                    dirty = True
                if dirty:
                    save_dispatch_job(job)
        if job is not None:
            register_active_callback_caller(caller_session_id)

    server_port = _local_server_wakeup_port()
    if server_port is not None:
        outcome = _poke_server_callback_drain(server_port, caller_session_id)
        if jid:
            reloaded = load_dispatch_job(jid)
            if reloaded is not None and (reloaded.delivery_state or "").strip().lower() == "delivered":
                return True
        if isinstance(outcome, dict) and outcome.get("delivered"):
            deliv_ids = outcome.get("delivered_job_ids")
            if not jid or not isinstance(deliv_ids, list) or jid in deliv_ids:
                return True
        return False

    if job is not None:
        debounce_ms = CALLBACK_INBOX_DEBOUNCE_MS
        outcome = callback_inbox_dispatcher.try_deliver_callback_inbox(
            caller_session_id,
            debounce_ms=debounce_ms,
        )
        # 无常驻 server 的独立 watcher 场景：同样遵守 300–500ms 空闲合批窗口，
        # 等待防抖窗口成熟后再尝试单次合并认领（防止并发完成子任务各自抢先单条唤醒主控）。
        for _ in range(4):
            reason = outcome.get("reason")
            if reason == "debouncing":
                remaining_ms = int(outcome.get("remaining_debounce_ms") or debounce_ms)
                time.sleep(min(max(remaining_ms + 20, 20), 600) / 1000.0)
            elif reason == "injecting":
                # 同会话另一并发 watcher 正在合批投递，短暂让出后回查是否已随批送达
                time.sleep(0.05)
            else:
                break
            reloaded_check = load_dispatch_job(jid) if jid else None
            if reloaded_check is not None and (reloaded_check.delivery_state or "").strip().lower() == "delivered":
                return True
            outcome = callback_inbox_dispatcher.try_deliver_callback_inbox(
                caller_session_id,
                debounce_ms=debounce_ms,
            )
        reloaded = load_dispatch_job(jid) if jid else None
        if reloaded is not None and (reloaded.delivery_state or "").strip().lower() == "delivered":
            return True
        if isinstance(outcome, dict) and outcome.get("delivered"):
            deliv_ids = outcome.get("delivered_job_ids") or []
            if jid in deliv_ids:
                return True
        return False

    # 无持久化 AsyncDispatchJob 的直发兜底（保持与 Next Task 物理隔离，直接尝试空闲直投）
    with workbench_queue.cross_process_inject_guard(caller_session_id) as acquired:
        if not acquired:
            return False
        try:
            return bool(
                workbench_queue._send_prompt(
                    caller_session_id,
                    callback_prompt,
                    cwd_hint,
                )
            )
        except Exception:
            return False


def _is_target_idle_resident(target_session_id: str) -> bool:
    """判断目标会话当前是否已作为常驻空闲会话存活（L1 警戒档位下复用常驻优先于冷启动）。"""
    tid = (target_session_id or "").strip()
    if not tid:
        return False
    if not _is_resident_interactive_alive(tid):
        return False
    try:
        from frago.server.services import workbench_queue

        return not workbench_queue.is_session_busy(tid)
    except Exception:
        return False


def _evaluate_background_dispatch_admission(
    *,
    job_id: str,
    caller_session_id: str,
    target_session_id: str,
    clone_depth: int = 0,
    is_resume_or_existing: bool = False,
) -> tuple[bool, dict[str, Any]]:
    """通过本体 `@ontological_action(admit_or_queue_dispatch)` 裁决本次后台派发立即放行或平滑入队。

    返回 ``(should_admit, meta)``。
    """
    if os.environ.get("FRAGO_RESOURCE_ADMISSION_ENABLED", "1").strip() == "0":
        return True, {"priority": "P2", "pressure_state": "L0_normal", "self_memory_ratio": 0.0, "reason": "disabled"}

    from frago.resource_boundary.admission import (
        classify_admission_priority,
        count_active_background_runs,
        evaluate_dispatch_admission,
        infer_caller_dispatch_depth,
        resolve_current_pressure_context,
    )

    caller_depth = max(
        0,
        int(clone_depth) - 1 if int(clone_depth) >= 2 else infer_caller_dispatch_depth(caller_session_id),
    )
    priority = classify_admission_priority(
        is_async_dispatch=True,
        caller_session_id=caller_session_id,
        caller_depth=caller_depth,
    )
    pressure_ctx = resolve_current_pressure_context()
    active_bg = count_active_background_runs()
    reuses_idle = bool(is_resume_or_existing and _is_target_idle_resident(target_session_id))
    decision = evaluate_dispatch_admission(
        priority=priority,
        pressure_ctx=pressure_ctx,
        active_background_count=active_bg,
        reuses_idle_resident=reuses_idle,
        job_id=job_id,
    )
    return decision.decision == "admit", {
        "priority": decision.priority,
        "pressure_state": decision.pressure_state,
        "self_memory_ratio": decision.self_memory_ratio,
        "reason": decision.reason,
        "active_background_count": decision.active_background_count,
        "concurrency_limit": decision.concurrency_limit,
    }


def execute_dispatch_turn_in_process(job: AsyncDispatchJob) -> tuple[int, str, str]:
    """在主服务事件循环线程池内执行单轮目标回合（严禁修改全局 ``os.environ``，保证多线程并发安全）。"""
    hydrate_dispatch_job_env(job)
    if job.kind == "clone":
        return _execute_clone_job(job)
    if job.kind == "employee":
        return _execute_employee_job(job)
    if job.kind == "drive_send":
        return _execute_drive_send_job(job)
    return _execute_worker_job(job)


def _try_handoff_to_server_event_loop(job_path: Path) -> bool:
    """优先将异步派发单交由主服务常驻事件循环托管，消除每单独立 Python 守候子进程。"""
    if os.environ.get("FRAGO_ASYNC_DISPATCH_FORCE_SUBPROCESS") == "1":
        return False
    job = load_dispatch_job(job_path)
    if job is None:
        return False
    # 同机托管的任一分支都可能读到落盘后已被脱敏的 env_list，先把真值留在进程内存交接槽里。
    register_dispatch_env_handoff(job.job_id, _secret_env_entries(job.env_list))

    # 1. 同进程内主服务事件循环正在运行：直接投递协程（0 子进程、0 网络开销）
    with contextlib.suppress(Exception):
        from frago.server.services.dispatch_runtime_service import (
            AsyncDispatchRuntimeService,
        )

        if AsyncDispatchRuntimeService.is_active_runtime():
            if AsyncDispatchRuntimeService.get_instance().submit_job(job.job_id):
                return True

    # 2. 外部 CLI 进程：通知本机主服务接管托管，收到 hosted_in_server_loop=True 后即免起守候子进程
    port = _lightweight_local_server_port()
    if port is None:
        return False
    try:
        import urllib.parse
        import urllib.request

        cid = (job.caller_session_id or "system").strip() or "system"
        url = (
            f"http://127.0.0.1:{port}/api/workbench/sessions/"
            f"{urllib.parse.quote(cid, safe='')}/dispatches/notify"
        )
        body = json.dumps(
            {
                "job_id": job.job_id,
                "run_in_server_loop": True,
                # 真凭据只在本机回环内存里转交一次，由服务端事件循环执行前还原（不落盘，#183）。
                "env_handoff": _secret_env_entries(job.env_list),
            },
            ensure_ascii=False,
        ).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=2.0) as resp:
            if resp.status == 200:
                payload = json.loads(resp.read().decode("utf-8") or "{}")
                if isinstance(payload, dict) and payload.get("hosted_in_server_loop") is True:
                    return True
    except Exception:
        return False
    return False


def _spawn_detached_watcher(
    job_path: Path,
    *,
    target_session_id: str,
    target_employee_id: str | None = None,
    clone_depth: int = 0,
) -> None:
    """将派发单交由主服务事件循环托管；仅离线无主服务时回落至脱离父进程组的后台 watcher。"""
    if _async_spawner_override is not None:
        _async_spawner_override(job_path)
        return

    if os.environ.get("FRAGO_ASYNC_DISPATCH_INLINE") == "1":
        execute_dispatch_job(job_path)
        return

    # Phase 2: 优先收归主服务事件循环单点协程托管，衍生独立守候进程数 = 0
    if _try_handoff_to_server_event_loop(job_path):
        return

    child_env = sanitize_child_env(
        os.environ,
        target_session_id=target_session_id,
        target_employee_id=target_employee_id,
        clone_depth=clone_depth,
    )
    # 落盘的 env_list 已脱敏，真凭据只经这个短命环境通道交给子进程，消费后即弹出（#183）。
    source_job = load_dispatch_job(job_path)
    handoff_entries = _secret_env_entries(getattr(source_job, "env_list", None))
    if handoff_entries:
        child_env[DISPATCH_ENV_HANDOFF_ENV] = json.dumps(handoff_entries, ensure_ascii=False)
    log_file = dispatch_logs_dir() / f"{job_path.stem}.log"
    with open(log_file, "a", encoding="utf-8") as log_fp:
        popen_kwargs: dict[str, Any] = {
            "stdin": subprocess.DEVNULL,
            "stdout": log_fp,
            "stderr": log_fp,
            "close_fds": True,
            "env": child_env,
        }
        if sys.platform == "win32":
            popen_kwargs["creationflags"] = (
                getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
                | getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
            )
        else:
            popen_kwargs["start_new_session"] = True

        subprocess.Popen(
            [sys.executable, "-m", "frago.session.async_dispatch", "--job-file", str(job_path)],
            **popen_kwargs,
        )


def dispatch_employee_turn_async(
    *,
    mode: str,
    caller_session_id: str,
    caller_cwd: str | None,
    employee_id: str,
    target_session_id: str,
    agent: str,
    cwd: str,
    prompt: str,
    task_summary: str,
    resume: str | None,
    model: str | None,
    profile_id: str | None = None,
    profile_name: str | None = None,
    model_source: str = "unknown",
    prompt_source: str = "inline",
    prompt_file: str | None = None,
    user_prompt: str | None = None,
    expects_callback: bool = True,
    caller_tool_call_id: str | None = None,
    supersede_key: str | None = None,
    replace_active: bool = False,
    caller_audience: str | None = None,
) -> AsyncDispatchJob:
    """登记同侪员工异步派发任务并拉起后台 watcher。"""
    from frago.employee.service import check_clone_recursion_guard

    check_clone_recursion_guard(caller_session_id, action=f"frago employee {mode}")
    _, caller_emp_id = is_employee_caller_session(caller_session_id)
    eff_caller_audience = _snapshot_caller_audience(caller_audience)
    clean_key = (supersede_key or "").strip() or None
    jump_ready = not _is_claim_based_new_dispatch(agent, mode, resume)
    clean_tool_call_id = (
        (caller_tool_call_id or "").strip()
        or (os.environ.get("FRAGO_CALLER_TOOL_CALL_ID") or "").strip()
        or None
    )
    with locked_file(_target_dispatch_lock_path(target_session_id), timeout_s=5.0, exclusive=True):
        _assert_target_session_available_for_caller(
            target_session_id,
            caller_session_id=caller_session_id,
        )
        job_id = f"disp-{uuid.uuid4().hex[:12]}"
        admitted, adm_meta = _evaluate_background_dispatch_admission(
            job_id=job_id,
            caller_session_id=caller_session_id,
            target_session_id=target_session_id,
            is_resume_or_existing=bool(resume),
        )
        now_iso = _utc_now()
        job = AsyncDispatchJob(
            job_id=job_id,
            kind="employee",
            mode=mode,
            caller_session_id=caller_session_id,
            caller_employee_id=caller_emp_id,
            caller_cwd=caller_cwd or os.getcwd(),
            target_session_id=target_session_id,
            target_name=employee_id,
            employee_id=employee_id,
            agent=agent,
            cwd=cwd,
            prompt=prompt,
            task_summary=task_summary[:240],
            resume=resume,
            model=model,
            profile_id=profile_id,
            profile_name=profile_name,
            model_source=model_source,
            prompt_source="file" if prompt_file else prompt_source,
            prompt_file=prompt_file,
            user_prompt=user_prompt if user_prompt is not None else task_summary,
            expects_callback=bool(expects_callback),
            caller_tool_call_id=clean_tool_call_id,
            launch_handle=target_session_id,
            claimed_at=now_iso if jump_ready else None,
            session_jump_ready=jump_ready,
            status="running" if admitted else "queued",
            admission_priority=str(adm_meta.get("priority") or "P2"),
            queued_at=None if admitted else now_iso,
            started_at=time.time() if admitted else None,
            queue_reason=None if admitted else str(adm_meta.get("reason") or "resource_boundary_queue"),
            enqueued_memory_ratio=float(adm_meta.get("self_memory_ratio") or 0.0),
            turn_seq=_next_turn_seq_for_target(
                target_session_id,
                agent_kernel=agent,
                origin="worker",
                employee_id=employee_id,
            ),
            abort_epoch=_current_abort_epoch_for_target(target_session_id),
            supersede_key=clean_key,
            caller_audience=eff_caller_audience,
            **_caller_tenant_snapshot(),
        )
        job_path = save_dispatch_job(job)
        if not admitted:
            from frago.resource_boundary.admission import compute_queue_position_for_job

            job.queue_position = compute_queue_position_for_job(job.job_id)
            save_dispatch_job(job)
        notify_dispatch_updated(caller_session_id, job_id=job.job_id)
        _record_dispatch_relation_best_effort(
            child_session_id=target_session_id,
            parent_session_id=caller_session_id,
            agent_type=agent,
            cwd=cwd,
            prompt_head=task_summary,
        )
        if replace_active or clean_key is not None:
            supersede_active_jobs_for_target(
                target_session_id,
                new_job_id=job.job_id,
                caller_session_id=caller_session_id,
                supersede_key=None if replace_active else clean_key,
            )
    if admitted:
        _spawn_detached_watcher(
            job_path,
            target_session_id=target_session_id,
            target_employee_id=employee_id,
        )
    return job


def dispatch_employee_clone_async(
    *,
    mode: str,
    caller_session_id: str,
    caller_cwd: str | None,
    employee_id: str,
    target_session_id: str,
    agent: str,
    cwd: str,
    prompt: str,
    task_summary: str,
    label: str | None = None,
    resume: str | None = None,
    model: str | None = None,
    profile_id: str | None = None,
    profile_name: str | None = None,
    model_source: str = "unknown",
    prompt_source: str = "inline",
    prompt_file: str | None = None,
    user_prompt: str | None = None,
    expects_callback: bool = True,
    caller_tool_call_id: str | None = None,
    timeout: int | None = None,
    supersede_key: str | None = None,
    replace_active: bool = False,
    caller_audience: str | None = None,
) -> AsyncDispatchJob:
    """登记执行岗 1 层同岗分身（clone）异步派发任务并拉起后台 watcher。"""
    from frago.employee.service import check_employee_clone_dispatch_guard
    from frago.session.session_origin import record_relation

    check_employee_clone_dispatch_guard(caller_session_id)
    eff_caller_audience = _snapshot_caller_audience(caller_audience)
    clean_key = (supersede_key or "").strip() or None
    clean_label = (label or "").strip() or None
    jump_ready = not _is_claim_based_new_dispatch(agent, mode, resume)
    clean_tool_call_id = (
        (caller_tool_call_id or "").strip()
        or (os.environ.get("FRAGO_CALLER_TOOL_CALL_ID") or "").strip()
        or None
    )
    with locked_file(_target_dispatch_lock_path(target_session_id), timeout_s=5.0, exclusive=True):
        _assert_target_session_available_for_caller(
            target_session_id,
            caller_session_id=caller_session_id,
        )
        job_id = f"disp-{uuid.uuid4().hex[:12]}"
        admitted, adm_meta = _evaluate_background_dispatch_admission(
            job_id=job_id,
            caller_session_id=caller_session_id,
            target_session_id=target_session_id,
            clone_depth=1,
            is_resume_or_existing=bool(resume),
        )
        now_iso = _utc_now()
        job = AsyncDispatchJob(
            job_id=job_id,
            kind="clone",
            mode=mode,
            caller_session_id=caller_session_id,
            caller_employee_id=employee_id,
            caller_cwd=caller_cwd or os.getcwd(),
            target_session_id=target_session_id,
            target_name=clean_label or employee_id,
            employee_id=employee_id,
            agent=agent,
            cwd=cwd,
            prompt=prompt,
            task_summary=(clean_label or task_summary)[:240],
            resume=resume,
            model=model,
            profile_id=profile_id,
            profile_name=profile_name,
            model_source=model_source,
            prompt_source="file" if prompt_file else prompt_source,
            prompt_file=prompt_file,
            user_prompt=user_prompt if user_prompt is not None else task_summary,
            expects_callback=bool(expects_callback),
            caller_tool_call_id=clean_tool_call_id,
            launch_handle=target_session_id,
            claimed_at=now_iso if jump_ready else None,
            session_jump_ready=jump_ready,
            timeout=timeout,
            clone_depth=1,
            clone_label=clean_label,
            status="running" if admitted else "queued",
            admission_priority=str(adm_meta.get("priority") or "P2"),
            queued_at=None if admitted else now_iso,
            started_at=time.time() if admitted else None,
            queue_reason=None if admitted else str(adm_meta.get("reason") or "resource_boundary_queue"),
            enqueued_memory_ratio=float(adm_meta.get("self_memory_ratio") or 0.0),
            turn_seq=_next_turn_seq_for_target(
                target_session_id,
                agent_kernel=agent,
                origin="terminal",
                employee_id=employee_id,
            ),
            abort_epoch=_current_abort_epoch_for_target(target_session_id),
            supersede_key=clean_key,
            caller_audience=eff_caller_audience,
            **_caller_tenant_snapshot(),
        )
        job_path = save_dispatch_job(job)
        if not admitted:
            from frago.resource_boundary.admission import compute_queue_position_for_job

            job.queue_position = compute_queue_position_for_job(job.job_id)
            save_dispatch_job(job)
        notify_dispatch_updated(caller_session_id, job_id=job.job_id)
        with contextlib.suppress(Exception):
            if _can_write_relation_ledger():
                record_relation(
                    kind="clone",
                    child_session_id=target_session_id,
                    parent_session_id=caller_session_id,
                    agent_type=agent,
                    cwd=cwd,
                    prompt_head=clean_label or task_summary,
                    employee_id=employee_id,
                    clone_depth=1,
                    label=clean_label,
                )
        is_explicit_resume = mode == "clone_resume" and bool(resume)
        if is_explicit_resume or replace_active or clean_key is not None:
            supersede_active_jobs_for_target(
                target_session_id,
                new_job_id=job.job_id,
                caller_session_id=caller_session_id,
                supersede_key=None if (is_explicit_resume or replace_active) else clean_key,
            )
    if admitted:
        _spawn_detached_watcher(
            job_path,
            target_session_id=target_session_id,
            target_employee_id=employee_id,
            clone_depth=1,
        )
    return job


def dispatch_worker_turn_async(
    *,
    mode: str,
    caller_session_id: str,
    caller_cwd: str | None,
    target_session_id: str,
    agent: str,
    cwd: str,
    prompt: str,
    task_summary: str,
    resume: str | None = None,
    model: str | None = None,
    profile_id: str | None = None,
    profile_name: str | None = None,
    model_source: str = "unknown",
    prompt_source: str = "inline",
    prompt_file: str | None = None,
    user_prompt: str | None = None,
    expects_callback: bool = True,
    caller_tool_call_id: str | None = None,
    timeout: int | None = None,
    env_list: list[str] | None = None,
    supersede_key: str | None = None,
    replace_active: bool = False,
    caller_audience: str | None = None,
) -> AsyncDispatchJob:
    """登记下属 Worker 异步派发任务并拉起后台 watcher。"""
    from frago.employee.service import check_execution_role_worker_dispatch_guard

    check_execution_role_worker_dispatch_guard(caller_session_id)
    if mode == "resume" or (resume and str(resume).strip()):
        validate_worker_resume_target_boundary(
            target_session_id,
            caller_session_id=caller_session_id,
            mode=mode,
        )
    _, caller_emp_id = is_employee_caller_session(caller_session_id)
    eff_caller_audience = _snapshot_caller_audience(caller_audience)
    clean_key = (supersede_key or "").strip() or None
    jump_ready = not _is_claim_based_new_dispatch(agent, mode, resume)
    clean_tool_call_id = (
        (caller_tool_call_id or "").strip()
        or (os.environ.get("FRAGO_CALLER_TOOL_CALL_ID") or "").strip()
        or None
    )
    with locked_file(_target_dispatch_lock_path(target_session_id), timeout_s=5.0, exclusive=True):
        _assert_target_session_available_for_caller(
            target_session_id,
            caller_session_id=caller_session_id,
        )
        job_id = f"disp-{uuid.uuid4().hex[:12]}"
        admitted, adm_meta = _evaluate_background_dispatch_admission(
            job_id=job_id,
            caller_session_id=caller_session_id,
            target_session_id=target_session_id,
            is_resume_or_existing=bool(resume),
        )
        now_iso = _utc_now()
        job = AsyncDispatchJob(
            job_id=job_id,
            kind="worker",
            mode=mode,
            caller_session_id=caller_session_id,
            caller_employee_id=caller_emp_id,
            caller_cwd=caller_cwd or os.getcwd(),
            target_session_id=target_session_id,
            target_name=target_session_id,
            employee_id=None,
            agent=agent,
            cwd=cwd,
            prompt=prompt,
            task_summary=task_summary[:240],
            resume=resume,
            model=model,
            profile_id=profile_id,
            profile_name=profile_name,
            model_source=model_source,
            prompt_source="file" if prompt_file else prompt_source,
            prompt_file=prompt_file,
            user_prompt=user_prompt if user_prompt is not None else prompt,
            expects_callback=bool(expects_callback),
            caller_tool_call_id=clean_tool_call_id,
            launch_handle=target_session_id,
            claimed_at=now_iso if jump_ready else None,
            session_jump_ready=jump_ready,
            timeout=timeout,
            env_list=list(env_list or []),
            status="running" if admitted else "queued",
            admission_priority=str(adm_meta.get("priority") or "P2"),
            queued_at=None if admitted else now_iso,
            started_at=time.time() if admitted else None,
            queue_reason=None if admitted else str(adm_meta.get("reason") or "resource_boundary_queue"),
            enqueued_memory_ratio=float(adm_meta.get("self_memory_ratio") or 0.0),
            turn_seq=_next_turn_seq_for_target(
                target_session_id,
                agent_kernel=agent,
                origin="worker",
            ),
            abort_epoch=_current_abort_epoch_for_target(target_session_id),
            supersede_key=clean_key,
            caller_audience=eff_caller_audience,
            **_caller_tenant_snapshot(),
        )
        job_path = save_dispatch_job(job)
        if not admitted:
            from frago.resource_boundary.admission import compute_queue_position_for_job

            job.queue_position = compute_queue_position_for_job(job.job_id)
            save_dispatch_job(job)
        notify_dispatch_updated(caller_session_id, job_id=job.job_id)
        _record_dispatch_relation_best_effort(
            child_session_id=target_session_id,
            parent_session_id=caller_session_id,
            agent_type=agent,
            cwd=cwd,
            prompt_head=task_summary,
        )
        is_explicit_resume = mode == "resume" and bool(resume)
        if is_explicit_resume or replace_active or clean_key is not None:
            supersede_active_jobs_for_target(
                target_session_id,
                new_job_id=job.job_id,
                caller_session_id=caller_session_id,
                supersede_key=None if (is_explicit_resume or replace_active) else clean_key,
            )
    if admitted:
        _spawn_detached_watcher(
            job_path,
            target_session_id=target_session_id,
            target_employee_id=None,
        )
    return job


def dispatch_drive_send_async(
    *,
    caller_session_id: str,
    caller_cwd: str | None,
    target_session_id: str,
    target_name: str,
    agent: str,
    cwd: str,
    prompt: str,
    model: str | None = None,
    profile_id: str | None = None,
    profile_name: str | None = None,
    model_source: str = "unknown",
    prompt_source: str = "inline",
    prompt_file: str | None = None,
    user_prompt: str | None = None,
    expects_callback: bool = True,
    caller_tool_call_id: str | None = None,
    timeout: float = 600.0,
    supersede_key: str | None = None,
    replace_active: bool = False,
    caller_audience: str | None = None,
) -> AsyncDispatchJob:
    """登记 ``frago agent send`` 异步派发任务并拉起后台 watcher。"""
    from frago.employee.service import check_execution_role_worker_dispatch_guard

    check_execution_role_worker_dispatch_guard(caller_session_id)
    _, caller_emp_id = is_employee_caller_session(caller_session_id)
    eff_caller_audience = _snapshot_caller_audience(caller_audience)
    clean_key = (supersede_key or "").strip() or None
    clean_tool_call_id = (
        (caller_tool_call_id or "").strip()
        or (os.environ.get("FRAGO_CALLER_TOOL_CALL_ID") or "").strip()
        or None
    )
    with locked_file(_target_dispatch_lock_path(target_session_id), timeout_s=5.0, exclusive=True):
        _assert_target_session_available_for_caller(
            target_session_id,
            caller_session_id=caller_session_id,
        )
        job_id = f"disp-{uuid.uuid4().hex[:12]}"
        admitted, adm_meta = _evaluate_background_dispatch_admission(
            job_id=job_id,
            caller_session_id=caller_session_id,
            target_session_id=target_session_id,
            is_resume_or_existing=True,
        )
        now_iso = _utc_now()
        job = AsyncDispatchJob(
            job_id=job_id,
            kind="drive_send",
            mode="send",
            caller_session_id=caller_session_id,
            caller_employee_id=caller_emp_id,
            caller_cwd=caller_cwd or os.getcwd(),
            target_session_id=target_session_id,
            target_name=target_name,
            employee_id=None,
            agent=agent,
            cwd=cwd,
            prompt=prompt,
            task_summary=prompt[:240],
            model=model,
            profile_id=profile_id,
            profile_name=profile_name,
            model_source=model_source,
            prompt_source="file" if prompt_file else prompt_source,
            prompt_file=prompt_file,
            user_prompt=user_prompt if user_prompt is not None else prompt,
            expects_callback=bool(expects_callback),
            caller_tool_call_id=clean_tool_call_id,
            launch_handle=target_session_id,
            claimed_at=now_iso,
            session_jump_ready=True,
            timeout=int(timeout),
            status="running" if admitted else "queued",
            admission_priority=str(adm_meta.get("priority") or "P2"),
            queued_at=None if admitted else now_iso,
            started_at=time.time() if admitted else None,
            queue_reason=None if admitted else str(adm_meta.get("reason") or "resource_boundary_queue"),
            enqueued_memory_ratio=float(adm_meta.get("self_memory_ratio") or 0.0),
            turn_seq=_next_turn_seq_for_target(
                target_session_id,
                agent_kernel=agent,
                origin="terminal",
            ),
            abort_epoch=_current_abort_epoch_for_target(target_session_id),
            supersede_key=clean_key,
            caller_audience=eff_caller_audience,
            **_caller_tenant_snapshot(),
        )
        job_path = save_dispatch_job(job)
        if not admitted:
            from frago.resource_boundary.admission import compute_queue_position_for_job

            job.queue_position = compute_queue_position_for_job(job.job_id)
            save_dispatch_job(job)
        notify_dispatch_updated(caller_session_id, job_id=job.job_id)
        if replace_active or clean_key is not None:
            supersede_active_jobs_for_target(
                target_session_id,
                new_job_id=job.job_id,
                caller_session_id=caller_session_id,
                supersede_key=None if replace_active else clean_key,
            )
    if admitted:
        _spawn_detached_watcher(
            job_path,
            target_session_id=target_session_id,
            target_employee_id=None,
        )
    return job


_AGY_MID_TURN_EXIT_PREFIX = "agy 本轮执行中途退出"


_DRIVER_EMPTY_ERROR_PREFIXES: tuple[str, ...] = (
    _AGY_MID_TURN_EXIT_PREFIX,
    "agy 本轮结束但未产出有效文本输出",
    "agy 启动期/早期无声退出",
    "agy 在进入就绪前等待人工确认",
    "agy 未产出任何有效文本回复",
    "AGY system error (ERROR_MESSAGE)",
)


def _is_driver_empty_error_text(text: str) -> bool:
    clean = str(text or "").strip()
    if not clean:
        return True
    if any(clean.startswith(prefix) for prefix in _DRIVER_EMPTY_ERROR_PREFIXES):
        return True
    return clean.startswith("tmux session ") and "disappeared mid-turn" in clean


def _agy_empty_exit_replay_block_reason(
    job: AsyncDispatchJob,
    resolved_sid: str,
    *,
    baseline_seq: int | None,
    answer_text: str,
    has_substantive: bool,
) -> str:
    """Only replay an empty failure when it is not an interrupted turn.

    Text output is insufficient evidence: tool calls may already have run.
    A resumed session with an unknown boundary is not safe to replay either.
    """
    if str(job.agent or "").strip().lower() != "agy":
        return ""
    clean = str(answer_text or "").strip()
    if clean.startswith(_AGY_MID_TURN_EXIT_PREFIX):
        return clean + " 未自动重试。"
    if clean.startswith("tmux session ") and "disappeared mid-turn" in clean:
        return f"agy 本轮执行中途退出，可能已产生副作用，未自动重试：{clean}"
    if has_substantive:
        return ""
    is_resume = bool(job.resume) or job.mode in {"resume", "clone_resume"}
    if baseline_seq is None and not is_resume:
        baseline_seq = 0  # A newly allocated session has no previous turn.
    next_seq = current_next_seq(resolved_sid)
    if baseline_seq is not None and next_seq is not None and next_seq > baseline_seq:
        return "agy 本轮转录已推进，可能已产生副作用，未自动重试。"
    if is_resume and (
        baseline_seq is None or next_seq is None or next_seq < baseline_seq
    ):
        return "agy 无法确认续接轮次未执行，可能已产生副作用，未自动重试。"
    return ""


def _has_substantive_turn_reply(
    agent: str,
    resolved_sid: str,
    *,
    baseline_seq: int | None,
    answer_text: str,
) -> bool:
    clean_ans = str(answer_text or "").strip()
    if clean_ans and not _is_driver_empty_error_text(clean_ans):
        return True
    clean_sid = str(resolved_sid or "").strip()
    if not clean_sid:
        return False
    if str(agent or "").strip().lower() == "agy":
        with contextlib.suppress(Exception):
            from frago.session.adapters.kernel_adapters import get_kernel_session_adapter

            verdict = get_kernel_session_adapter("agy").probe_turn_completion(clean_sid)
            if (
                verdict is not None
                and not getattr(verdict, "unknown", False)
                and verdict.done
                and str(verdict.final_text or "").strip()
            ):
                return True
    with contextlib.suppress(Exception):
        report = extract_task_interval_report(
            clean_sid,
            baseline_seq=baseline_seq,
            offload=False,
        )
        if str(report.full_text or "").strip():
            return True
    return False


def _is_unclaimed_agy_placeholder(
    agent: str,
    resolved_sid: str,
    old_target: str,
    *,
    active_target: str = "",
) -> bool:
    if str(agent or "").strip().lower() != "agy":
        return False
    clean_sid = str(resolved_sid or "").strip()
    if not clean_sid:
        return True
    placeholder_handles = {
        h for h in (str(old_target or "").strip(), str(active_target or "").strip()) if h
    }
    if placeholder_handles and clean_sid not in placeholder_handles:
        return False
    if (frago_home() / "sessions" / "agy" / clean_sid).is_dir():
        return False
    with contextlib.suppress(Exception):
        from frago.session import agy_store

        if agy_store.get_binding(clean_sid):
            return False
        if agy_store.has_conversation(clean_sid):
            return False
    return True


def _format_agy_empty_exit_error(*, retries_done: int, detail: str, turn_status: str) -> str:
    suffix = f"：{detail}" if detail else ""
    if retries_done > 0:
        return (
            f"agy 启动期/早期无声退出且未产出有效回复"
            f"（已自动重试 {retries_done} 次仍失败，status={turn_status}）{suffix}。"
            "请检查 agy 登录态、模型配置或重新派发。"
        )
    return (
        f"agy 启动期/早期无声退出且未产出有效回复（status={turn_status}）{suffix}。"
        "请检查 agy 登录态、模型配置或重新派发。"
    )


def _execute_employee_job(job: AsyncDispatchJob) -> tuple[int, str, str]:
    """在后台 watcher 中执行同侪员工回合。"""
    import inspect

    import frago.cli.employee_commands as emp_cli
    from frago.employee import get_post, save_post
    from frago.session.session_origin import record_relation

    fn = emp_cli._run_agent_turn_for_employee
    sig = inspect.signature(fn)
    old_target = job.target_session_id
    is_agy = str(job.agent or "").strip().lower() == "agy"
    pre_baseline_seq = 0 if job.mode == "new" else current_next_seq(old_target)

    active_target = old_target
    real_sid: str | None = old_target
    turn_status = "error"
    answer_text = ""
    retries_done = 0
    replay_block_reason = ""
    last_exc: Exception | None = None
    exc_detail = ""

    for attempt in range(2):
        if attempt > 0 and is_job_superseded(job)[0]:
            break
        kwargs: dict[str, Any] = {
            "cwd": job.cwd,
            "timeout_s": _resolve_effective_dispatch_timeout(job),
        }
        if "session_id" in sig.parameters:
            kwargs["session_id"] = active_target
        if "employee_id" in sig.parameters:
            kwargs["employee_id"] = job.employee_id
        if "model" in sig.parameters and job.model:
            kwargs["model"] = job.model
        if "profile_id" in sig.parameters and job.profile_id:
            kwargs["profile_id"] = job.profile_id

        last_exc = None
        exc_detail = ""
        try:
            real_sid, turn_status, answer_text = fn(job.agent, job.prompt, **kwargs)
        except PermissionError:
            # 确定性权限异常：重试一次还是同一个结果，直接快败，
            # 不进 agy 空退兜底、不套误导文案（#186 缺陷 2）。
            raise
        except Exception as exc:
            if not is_agy or (attempt > 0 and retries_done == 0):
                raise
            last_exc = exc
            exc_detail = str(exc).strip()
            real_sid = active_target
            turn_status = "error"
            answer_text = ""

        norm_attempt_status = str(turn_status or "error").strip().lower()
        resolved_attempt_sid = (
            (_resolve_bound_session_id(real_sid)[0] if real_sid else None)
            or _resolve_bound_session_id(active_target)[0]
            or _resolve_bound_session_id(old_target)[0]
            or real_sid
            or active_target
        )
        if norm_attempt_status == "ok":
            turn_status = "ok"
            break
        if norm_attempt_status == "needs_input":
            turn_status = "needs_input"
            break

        has_substantive = _has_substantive_turn_reply(
            job.agent,
            resolved_attempt_sid,
            baseline_seq=pre_baseline_seq,
            answer_text=answer_text,
        )
        replay_block_reason = _agy_empty_exit_replay_block_reason(
            job,
            resolved_attempt_sid,
            baseline_seq=pre_baseline_seq,
            answer_text=answer_text,
            has_substantive=has_substantive,
        )
        if (
            attempt == 0
            and is_agy
            and not has_substantive
            and not replay_block_reason
            and not is_job_superseded(job)[0]
        ):
            retries_done = 1
            if job.mode != "resume":
                active_target = str(uuid.uuid4())
            logger.warning(
                "agy employee startup/early empty exit on attempt 1; retrying once "
                "(job=%s, old_target=%s, next_target=%s, status=%s)",
                job.job_id,
                old_target,
                active_target,
                norm_attempt_status,
            )
            continue
        if last_exc is not None and retries_done == 0 and not replay_block_reason:
            raise last_exc
        turn_status = norm_attempt_status
        break

    resolved_sid = (
        (_resolve_bound_session_id(real_sid)[0] if real_sid else None)
        or _resolve_bound_session_id(active_target)[0]
        or _resolve_bound_session_id(old_target)[0]
        or real_sid
        or active_target
    )
    if resolved_sid and resolved_sid != old_target:
        job.target_session_id = resolved_sid
        if job.target_name == old_target:
            job.target_name = resolved_sid
        save_dispatch_job(job)
    elif resolved_sid:
        job.target_session_id = resolved_sid

    norm_status = str(turn_status or "error").strip().lower()
    ok = norm_status == "ok"
    clean_ans = str(answer_text or "").strip()
    unclaimed_agy = (not ok) and _is_unclaimed_agy_placeholder(
        job.agent,
        job.target_session_id,
        old_target,
        active_target=active_target,
    )

    if not unclaimed_agy:
        with contextlib.suppress(Exception):
            record_relation(
                kind="dispatch",
                child_session_id=job.target_session_id,
                parent_session_id=job.caller_session_id,
                agent_type=job.agent,
                cwd=job.cwd,
                prompt_head=job.task_summary,
            )

    if job.employee_id:
        with contextlib.suppress(Exception):
            rec = get_post(job.employee_id)
            if rec is not None:
                keep_active_handle = (
                    not unclaimed_agy
                    and bool(job.target_session_id)
                    and (
                        norm_status == "needs_input"
                        or getattr(job, "blocked_reason", None) == "decision_card"
                    )
                )
                drop_ids = {old_target}
                if not keep_active_handle and job.target_session_id:
                    drop_ids.add(job.target_session_id)
                cleaned_ids = [
                    s for s in rec.active_session_ids if s and s not in drop_ids
                ]
                if (
                    keep_active_handle
                    and job.target_session_id
                    and job.target_session_id not in cleaned_ids
                ):
                    cleaned_ids.append(job.target_session_id)
                if cleaned_ids != rec.active_session_ids:
                    rec.active_session_ids = cleaned_ids
                    save_post(rec)

    if ok:
        err = ""
    elif replay_block_reason:
        err = replay_block_reason + (f"：{exc_detail}" if exc_detail else "")
        clean_ans = ""
    elif (
        is_agy
        and norm_status != "needs_input"
        and (retries_done > 0 or _is_driver_empty_error_text(clean_ans))
        and not _has_substantive_turn_reply(
            job.agent,
            job.target_session_id,
            baseline_seq=pre_baseline_seq,
            answer_text=clean_ans,
        )
    ):
        detail = exc_detail or (
            clean_ans if clean_ans and not _is_driver_empty_error_text(clean_ans) else ""
        )
        err = _format_agy_empty_exit_error(
            retries_done=retries_done,
            detail=detail,
            turn_status=norm_status,
        )
        clean_ans = ""
    else:
        err = (
            f"Employee turn ended with status '{norm_status}': {clean_ans}"
            if clean_ans
            else f"Employee turn ended with status '{norm_status}'"
        )
    _closeout_dispatch_target(
        job,
        turn_status=norm_status,
        answer_text=clean_ans,
        error_text=err,
        old_target=old_target,
    )
    rc = 0 if ok else (2 if norm_status == "needs_input" else 1)
    return rc, clean_ans, err


def _execute_clone_job(job: AsyncDispatchJob) -> tuple[int, str, str]:
    """在后台 watcher 中执行执行岗 1 层同岗分身回合（严禁写入员工主账本 active_session_ids）。"""
    import inspect

    import frago.cli.employee_commands as emp_cli
    from frago.session.session_origin import record_relation

    old_target = job.target_session_id
    fn = emp_cli._run_agent_turn_for_employee
    sig = inspect.signature(fn)
    is_agy = str(job.agent or "").strip().lower() == "agy"
    pre_baseline_seq = 0 if job.mode != "clone_resume" else current_next_seq(old_target)

    active_target = old_target
    real_sid: str | None = old_target
    turn_status = "error"
    answer_text = ""
    retries_done = 0
    replay_block_reason = ""
    last_exc: Exception | None = None
    exc_detail = ""

    for attempt in range(2):
        if attempt > 0 and is_job_superseded(job)[0]:
            break
        kwargs: dict[str, Any] = {
            "cwd": job.cwd,
            "session_id": active_target,
            "timeout_s": _resolve_effective_dispatch_timeout(job),
        }
        if "employee_id" in sig.parameters:
            kwargs["employee_id"] = job.employee_id
        if "model" in sig.parameters:
            kwargs["model"] = job.model
        if "profile_id" in sig.parameters:
            kwargs["profile_id"] = job.profile_id
        if "clone_depth" in sig.parameters:
            kwargs["clone_depth"] = max(1, int(job.clone_depth or 1))

        last_exc = None
        exc_detail = ""
        try:
            real_sid, turn_status, answer_text = fn(job.agent, job.prompt, **kwargs)
        except PermissionError:
            # 确定性权限异常：直接快败，不重试、不套 agy 空退文案（#186）。
            raise
        except Exception as exc:
            if not is_agy or (attempt > 0 and retries_done == 0):
                raise
            last_exc = exc
            exc_detail = str(exc).strip()
            real_sid = active_target
            turn_status = "error"
            answer_text = ""

        norm_attempt_status = str(turn_status or "error").strip().lower()
        resolved_attempt_sid = (
            (_resolve_bound_session_id(real_sid)[0] if real_sid else None)
            or _resolve_bound_session_id(active_target)[0]
            or _resolve_bound_session_id(old_target)[0]
            or real_sid
            or active_target
        )
        if norm_attempt_status == "ok":
            turn_status = "ok"
            break
        if norm_attempt_status == "needs_input":
            turn_status = "needs_input"
            break

        has_substantive = _has_substantive_turn_reply(
            job.agent,
            resolved_attempt_sid,
            baseline_seq=pre_baseline_seq,
            answer_text=answer_text,
        )
        replay_block_reason = _agy_empty_exit_replay_block_reason(
            job,
            resolved_attempt_sid,
            baseline_seq=pre_baseline_seq,
            answer_text=answer_text,
            has_substantive=has_substantive,
        )
        if (
            attempt == 0
            and is_agy
            and not has_substantive
            and not replay_block_reason
            and not is_job_superseded(job)[0]
        ):
            retries_done = 1
            if job.mode != "clone_resume":
                active_target = str(uuid.uuid4())
            continue
        if last_exc is not None and retries_done == 0 and not replay_block_reason:
            raise last_exc
        turn_status = norm_attempt_status
        break

    resolved_sid = (
        (_resolve_bound_session_id(real_sid)[0] if real_sid else None)
        or _resolve_bound_session_id(active_target)[0]
        or _resolve_bound_session_id(old_target)[0]
        or real_sid
        or active_target
    )
    if resolved_sid and resolved_sid != old_target:
        job.target_session_id = resolved_sid
        save_dispatch_job(job)
    elif resolved_sid:
        job.target_session_id = resolved_sid

    norm_status = str(turn_status or "error").strip().lower()
    ok = norm_status == "ok"
    clean_ans = str(answer_text or "").strip()
    unclaimed_agy = (not ok) and _is_unclaimed_agy_placeholder(
        job.agent,
        job.target_session_id,
        old_target,
        active_target=active_target,
    )

    if not unclaimed_agy:
        with contextlib.suppress(Exception):
            record_relation(
                kind="clone",
                child_session_id=job.target_session_id,
                parent_session_id=job.caller_session_id,
                agent_type=job.agent,
                cwd=job.cwd,
                prompt_head=job.clone_label or job.task_summary,
                employee_id=job.employee_id,
                clone_depth=max(1, int(job.clone_depth or 1)),
                label=job.clone_label,
            )

    if ok:
        err = ""
    elif replay_block_reason:
        err = replay_block_reason + (f"：{exc_detail}" if exc_detail else "")
        clean_ans = ""
    elif (
        is_agy
        and norm_status != "needs_input"
        and (retries_done > 0 or _is_driver_empty_error_text(clean_ans))
        and not _has_substantive_turn_reply(
            job.agent,
            job.target_session_id,
            baseline_seq=pre_baseline_seq,
            answer_text=clean_ans,
        )
    ):
        detail = exc_detail or (
            clean_ans if clean_ans and not _is_driver_empty_error_text(clean_ans) else ""
        )
        err = _format_agy_empty_exit_error(
            retries_done=retries_done,
            detail=detail,
            turn_status=norm_status,
        )
        clean_ans = ""
    else:
        err = (
            f"Employee clone turn ended with status '{norm_status}': {clean_ans}"
            if clean_ans
            else f"Employee clone turn ended with status '{norm_status}'"
        )
    _closeout_dispatch_target(
        job,
        turn_status=norm_status,
        answer_text=clean_ans,
        error_text=err,
        old_target=old_target,
    )
    rc = 0 if ok else (2 if norm_status == "needs_input" else 1)
    return rc, clean_ans, err


def _execute_worker_job(job: AsyncDispatchJob) -> tuple[int, str, str]:
    """在后台 watcher 中执行下属 Worker 回合。"""
    import inspect

    import frago.cli.agent_command as agent_cli
    from frago.session.session_origin import record_relation

    old_target = job.target_session_id
    fn = agent_cli._run_worker_turn_sync
    sig = inspect.signature(fn)
    is_agy = str(job.agent or "").strip().lower() == "agy"
    pre_baseline_seq = 0 if job.mode == "new" else current_next_seq(old_target)

    active_target = old_target
    real_sid: str | None = old_target
    turn_status = "error"
    answer_text = ""
    retries_done = 0
    replay_block_reason = ""
    last_exc: Exception | None = None
    exc_detail = ""

    for attempt in range(2):
        if attempt > 0 and is_job_superseded(job)[0]:
            break
        worker_kwargs: dict[str, Any] = {
            "agent_type": job.agent,
            "session_id": active_target,
            "native_session_id": bool(job.resume),
            "cwd": job.cwd,
            "timeout": int(job.timeout or 0),
            "model": job.model,
            "env_list": job.env_list,
        }
        if "profile_id" in sig.parameters:
            worker_kwargs["profile_id"] = job.profile_id
        if "caller_session_id" in sig.parameters:
            worker_kwargs["caller_session_id"] = job.caller_session_id

        last_exc = None
        exc_detail = ""
        try:
            real_sid, turn_status, answer_text = fn(job.prompt, **worker_kwargs)
        except PermissionError:
            # 确定性权限异常：直接快败，不重试、不套 agy 空退文案（#186）。
            raise
        except Exception as exc:
            if not is_agy or (attempt > 0 and retries_done == 0):
                raise
            last_exc = exc
            exc_detail = str(exc).strip()
            real_sid = active_target
            turn_status = "error"
            answer_text = ""

        norm_attempt_status = str(turn_status or "error").strip().lower()
        resolved_attempt_sid = (
            (_resolve_bound_session_id(real_sid)[0] if real_sid else None)
            or _resolve_bound_session_id(active_target)[0]
            or _resolve_bound_session_id(old_target)[0]
            or real_sid
            or active_target
        )
        if norm_attempt_status == "ok":
            turn_status = "ok"
            break
        if norm_attempt_status == "needs_input":
            turn_status = "needs_input"
            break

        has_substantive = _has_substantive_turn_reply(
            job.agent,
            resolved_attempt_sid,
            baseline_seq=pre_baseline_seq,
            answer_text=answer_text,
        )
        replay_block_reason = _agy_empty_exit_replay_block_reason(
            job,
            resolved_attempt_sid,
            baseline_seq=pre_baseline_seq,
            answer_text=answer_text,
            has_substantive=has_substantive,
        )
        if (
            attempt == 0
            and is_agy
            and not has_substantive
            and not replay_block_reason
            and not is_job_superseded(job)[0]
        ):
            retries_done = 1
            if job.mode != "resume":
                active_target = str(uuid.uuid4())
            logger.warning(
                "agy worker startup/early empty exit on attempt 1; retrying once "
                "(job=%s, old_target=%s, next_target=%s, status=%s)",
                job.job_id,
                old_target,
                active_target,
                norm_attempt_status,
            )
            continue
        if last_exc is not None and retries_done == 0 and not replay_block_reason:
            raise last_exc
        turn_status = norm_attempt_status
        break

    resolved_sid = (
        (_resolve_bound_session_id(real_sid)[0] if real_sid else None)
        or _resolve_bound_session_id(active_target)[0]
        or _resolve_bound_session_id(old_target)[0]
        or real_sid
        or active_target
    )
    if resolved_sid and resolved_sid != old_target:
        job.target_session_id = resolved_sid
        if job.target_name == old_target:
            job.target_name = resolved_sid
        save_dispatch_job(job)
    elif resolved_sid:
        job.target_session_id = resolved_sid

    norm_status = str(turn_status or "error").strip().lower()
    ok = norm_status == "ok"
    clean_ans = str(answer_text or "").strip()
    unclaimed_agy = (not ok) and _is_unclaimed_agy_placeholder(
        job.agent,
        job.target_session_id,
        old_target,
        active_target=active_target,
    )

    if not unclaimed_agy:
        with contextlib.suppress(Exception):
            record_relation(
                kind="dispatch",
                child_session_id=job.target_session_id,
                parent_session_id=job.caller_session_id,
                agent_type=job.agent,
                cwd=job.cwd,
                prompt_head=job.task_summary,
            )

    if ok:
        err = ""
    elif replay_block_reason:
        err = replay_block_reason + (f"：{exc_detail}" if exc_detail else "")
        clean_ans = ""
    elif (
        is_agy
        and norm_status != "needs_input"
        and (retries_done > 0 or _is_driver_empty_error_text(clean_ans))
        and not _has_substantive_turn_reply(
            job.agent,
            job.target_session_id,
            baseline_seq=pre_baseline_seq,
            answer_text=clean_ans,
        )
    ):
        detail = exc_detail or (
            clean_ans if clean_ans and not _is_driver_empty_error_text(clean_ans) else ""
        )
        err = _format_agy_empty_exit_error(
            retries_done=retries_done,
            detail=detail,
            turn_status=norm_status,
        )
        clean_ans = ""
    else:
        err = (
            f"Worker turn ended with status '{norm_status}': {clean_ans}"
            if clean_ans
            else f"Worker turn ended with status '{norm_status}'"
        )
    _closeout_dispatch_target(
        job,
        turn_status=norm_status,
        answer_text=clean_ans,
        error_text=err,
        old_target=old_target,
    )
    rc = 0 if ok else (2 if norm_status == "needs_input" else 1)
    return rc, clean_ans, err


def _execute_drive_send_job(job: AsyncDispatchJob) -> tuple[int, str, str]:
    """在后台 watcher 中执行 ``frago agent send`` 并等待目标回合完成。"""
    from frago.agent_driver.driver import load_driver
    from frago.cli.drive_command import (
        _bind_session,
        _refresh_tmux_name,
        _resolve_or_die,
        _try_clear_residual_input,
        make_runner,
    )

    name = job.target_name or job.target_session_id
    try:
        entry = _resolve_or_die(name)
        runner = make_runner()
        driver = load_driver(entry.agent_type)
        session = _bind_session(entry, driver, runner)
        pane = session.capture_pane()
        healed = False
        if not driver.ready_signal.matches(pane):
            pane, healed = _try_clear_residual_input(session, driver, pane)
        if not (healed or driver.ready_signal.matches(pane)):
            err_msg = f"Session {name!r} is not ready for input"
            _closeout_dispatch_target(job, turn_status="error", error_text=err_msg)
            return 1, "", err_msg
        _eff_timeout = _resolve_effective_dispatch_timeout(job)
        result = session.send(
            job.prompt,
            timeout_s=_eff_timeout if _eff_timeout > 0 else None,
        )
        _refresh_tmux_name(entry, session)
        norm_status = str(result.status or "ok").strip().lower()
        ok = norm_status == "ok"
        ans = str(result.text or "").strip()
        err_msg = "" if ok else f"status={norm_status}"
        _closeout_dispatch_target(
            job,
            turn_status=norm_status,
            answer_text=ans,
            error_text=err_msg,
        )
        rc = 0 if ok else (2 if norm_status == "needs_input" else 1)
        return rc, ans, err_msg
    except Exception as exc:
        _closeout_dispatch_target(job, turn_status="error", error_text=str(exc))
        return 1, "", str(exc)


def _apply_task_interval_report(
    job: AsyncDispatchJob,
    raw_output: str,
    *,
    baseline_seq: int | None,
) -> str:
    """统一提取当次任务区间全部实质 assistant 正文，并在超限/多轮时旁路落盘只读报告。"""
    resolved_sid = _resolve_bound_session_id(job.target_session_id)[0] or job.target_session_id
    report = extract_task_interval_report(
        resolved_sid,
        baseline_seq=baseline_seq,
        fallback_text=raw_output,
        threshold=_CALLBACK_BODY_MAX_CHARS,
        head_chars=_CALLBACK_BODY_HEAD_CHARS,
        offload=True,
        job_id=job.job_id,
        base_home=frago_home(),
    )
    job.report_file = report.report_file
    job.report_total_chars = report.total_chars
    job.report_truncated = report.truncated
    return report.full_text


def execute_dispatch_job(job_path: Path) -> AsyncDispatchJob | None:
    """后台 watcher 主流程：执行目标回合 -> 等待子级联任务 -> 组装报文并回投父会话。"""
    job = load_dispatch_job(job_path)
    if job is None:
        return None
    hydrate_dispatch_job_env(job)

    superseded, sup_by = is_job_superseded(job)
    if superseded:
        return _mark_job_superseded(job, superseded_by=sup_by)

    orig_env = dict(os.environ)
    try:
        # 清洗当前后台进程环境变量，确保子回合内 resolve_self() 指向 target_session_id
        # 并单向继承受限租户锁定态（严禁子 Worker 脱锁提权）。
        cleaned = sanitize_child_env(
            os.environ,
            target_session_id=job.target_session_id,
            target_employee_id=job.employee_id,
            clone_depth=max(1, int(job.clone_depth or 1)) if job.kind == "clone" else 0,
            inherited_tenant_trust_tier=getattr(job, "caller_tenant_trust_tier", None),
            inherited_channel_instance=getattr(job, "caller_channel_instance", None),
            inherited_channel=getattr(job, "caller_channel", None),
            inherited_conv_key=getattr(job, "caller_conv_key", None),
            inherited_session_origin=getattr(job, "caller_session_origin", None),
        )
        strip_keys = frozenset(child_agent_strip_env())
        for k in list(os.environ.keys()):
            if k in strip_keys:
                os.environ.pop(k, None)
        for k, v in cleaned.items():
            os.environ[k] = v

        job.watcher_pid = os.getpid()
        job.watcher_started_at = _get_process_start_time(job.watcher_pid) or time.time()
        # Execution timeout starts ONLY when actually dequeued/started, NEVER including queue wait.
        job.started_at = job.started_at or time.time()
        job.status = "running"
        save_dispatch_job(job)

        if job.kind == "worker" and job.mode == "new":
            baseline_seq: int | None = 0
        else:
            pre_sid = _resolve_bound_session_id(job.target_session_id)[0] or job.target_session_id
            baseline_seq = current_next_seq(pre_sid)

        job_disk_path = dispatch_store_dir() / f"{job.job_id}.json"

        try:
            if job.kind == "clone":
                rc, out, err = _execute_clone_job(job)
            elif job.kind == "employee":
                rc, out, err = _execute_employee_job(job)
            elif job.kind == "drive_send":
                rc, out, err = _execute_drive_send_job(job)
            else:
                rc, out, err = _execute_worker_job(job)

            superseded, sup_by = is_job_superseded(job)
            if superseded:
                return _mark_job_superseded(job, superseded_by=sup_by)

            # 多跳屏障：若目标会话（如同侪员工 B）在回合内又发起了子异步派发，等待其收口并提取最终结论
            cascaded_out = wait_for_pending_child_dispatches(
                job.target_session_id,
                timeout_s=float(job.timeout or 1800.0),
                job=job,
            )
            if cascaded_out:
                out = cascaded_out

            full_out = _apply_task_interval_report(
                job,
                out or "",
                baseline_seq=baseline_seq,
            )

            # #134：若目标会话停在未作答的人类决策卡，主动登记阻塞卡点并向调用方透出上下文
            decision_card = _detect_target_decision_card(
                job.target_session_id,
                output_text=full_out,
            )
            if decision_card is not None:
                _mark_job_blocked_by_decision_card(job, decision_card)

            # Issue #145: 持久化执行结果前必须持锁回读磁盘作废标记，防止无锁整文件覆写抹掉 superseded
            with locked_file(job_disk_path):
                disk_job = load_dispatch_job(job_disk_path)
                if _is_disk_job_superseded(disk_job):
                    return disk_job  # type: ignore[return-value]
                job.exit_code = int(rc)
                job.output = full_out
                job.error = err or ""
                job.execution_completed_at = job.execution_completed_at or _utc_now()
                job.status = "running"
                save_dispatch_job(job)
        except Exception as exc:
            superseded, sup_by = is_job_superseded(job)
            if superseded:
                return _mark_job_superseded(job, superseded_by=sup_by)
            _closeout_dispatch_target(
                job,
                turn_status="error",
                error_text=str(exc),
            )
            with locked_file(job_disk_path):
                disk_job = load_dispatch_job(job_disk_path)
                if _is_disk_job_superseded(disk_job):
                    return disk_job  # type: ignore[return-value]
                job.exit_code = 1
                job.error = str(exc)
                job.execution_completed_at = job.execution_completed_at or _utc_now()
                job.status = "running"
                save_dispatch_job(job)

        superseded, sup_by = is_job_superseded(job)
        if superseded:
            return _mark_job_superseded(job, superseded_by=sup_by)

        # 后台子任务已完成：在文件锁内回读磁盘真态，防止覆盖服务端并发推进的 delivering/delivered 或 superseded
        with locked_file(job_disk_path):
            disk_job = load_dispatch_job(job_disk_path)
            if _is_disk_job_superseded(disk_job):
                return disk_job  # type: ignore[return-value]
            disk_delivery_state = (
                (getattr(disk_job, "delivery_state", None) or "").strip().lower()
                if disk_job is not None
                else ""
            )
            if disk_delivery_state in ("delivering", "delivered"):
                job.delivery_state = disk_delivery_state
                if disk_job is not None:
                    job.status = disk_job.status
                    job.delivered_at = disk_job.delivered_at or job.delivered_at
                    job.completed_at = disk_job.completed_at or job.completed_at
            else:
                job.status = "delivering"
                job.delivery_state = "queued"
            job.worker_finished_at = job.worker_finished_at or _utc_now()
            save_dispatch_job(job)
        register_active_callback_caller(job.caller_session_id)
        notify_dispatch_updated(job.caller_session_id, job_id=job.job_id)

        callback_prompt = format_callback_prompt(job)
        delivered = False
        delivery_err: str | None = None
        delivery_exc: BaseException | None = None
        try:
            delivered = deliver_callback_to_session(
                job.caller_session_id,
                callback_prompt,
                job_id=job.job_id,
                cwd_hint=job.caller_cwd,
            )
        except Exception as exc:
            delivered = False
            delivery_exc = exc
            delivery_err = str(exc)

        with locked_file(job_disk_path):
            cur_job = load_dispatch_job(job_disk_path) or job
            if cur_job.status == "superseded":
                pass
            elif delivered:
                _converge_job_to_delivered_locked(
                    job.job_id,
                    exit_code=job.exit_code,
                    allow_from_failed_reason="Confirmed delivered by watcher callback",
                )
                _refresh_caller_callback_index(job.caller_session_id)
            else:
                # 1. 权威已送达优先：锁内检查磁盘真态与发起方持久化回执，绝不倒写终态 delivered
                receipt = _read_caller_queue_receipt(job.caller_session_id)
                delivered_jobs = {str(j) for j in (receipt.get("delivered_job_ids") or []) if j}
                inflight_job_id = str(receipt.get("inflight_job_id") or "").strip()

                if cur_job.delivery_state == "delivered" or job.job_id in delivered_jobs:
                    _converge_job_to_delivered_locked(
                        job.job_id,
                        exit_code=job.exit_code,
                        allow_from_failed_reason="Confirmed delivered in caller queue receipt",
                    )
                    _refresh_caller_callback_index(job.caller_session_id)
                # 2. 服务端 pop-before-send / inflight 投喂窗口保护：严禁误落 failed / permanent 或倒写 queued
                elif cur_job.delivery_state == "delivering" or inflight_job_id == job.job_id:
                    logger.info(
                        "Dispatch job %s is currently delivering/inflight (disk=%s, inflight=%s); "
                        "retaining state for server/patrol convergence",
                        job.job_id,
                        cur_job.delivery_state,
                        inflight_job_id,
                    )
                else:
                    is_transient_err = _is_transient_delivery_error(delivery_exc, delivery_err)
                    attempts = int(getattr(cur_job, "delivery_attempts", 0) or 0)
                    if cur_job.delivery_state == "queued" and is_transient_err:
                        # 瞬态异常（如 ImportError 降级直写队列）经 queued -> delivering -> queued 记录退避与失败分类
                        retry_at = _compute_next_retry_at(attempts)
                        record_callback_delivery_outcome(
                            job.job_id,
                            from_state="queued",
                            to_state="delivering",
                            prior_delivery_state=cur_job.delivery_state,
                        )
                        cur_job = load_dispatch_job(job_disk_path) or cur_job
                        if cur_job.delivery_state == "delivering":
                            record_callback_delivery_outcome(
                                job.job_id,
                                from_state="delivering",
                                to_state="queued",
                                reason=delivery_err
                                or "Transient delivery error; retained in CallbackInbox/queue for patrol",
                                prior_delivery_state=cur_job.delivery_state,
                                failure_kind="transient",
                                next_retry_at=retry_at,
                            )
                    register_active_callback_caller(job.caller_session_id)

        reloaded = load_dispatch_job(job.job_id)
        if reloaded is not None:
            job = reloaded
        sys.stderr.write(
            f"[{_utc_now()}] [watcher-finalize] job={job.job_id} worker_rc={job.exit_code} "
            f"delivery_state={job.delivery_state} job_status={job.status} error={job.delivery_error or job.error}\n"
        )
        sys.stderr.flush()
        return job
    finally:
        os.environ.clear()
        os.environ.update(orig_env)


def _read_caller_queue_receipt(caller_session_id: str) -> dict[str, Any]:
    try:
        from frago.server.services import workbench_queue

        receipt = workbench_queue.get_queue_delivery_receipt(caller_session_id)
        return receipt if isinstance(receipt, dict) else {}
    except Exception:
        return _lightweight_read_queue_receipt(caller_session_id)


def _read_caller_delivered_job_ids(caller_session_id: str) -> set[str]:
    receipt = _read_caller_queue_receipt(caller_session_id)
    return {str(j) for j in (receipt.get("delivered_job_ids") or []) if j}


def _ensure_job_enqueued_idempotently_with_status(
    job: AsyncDispatchJob,
) -> tuple[str | None, bool, bool]:
    """确保 ``job`` 对应的回传报文幂等进入发起方队列，返回 ``(item_id, already_delivered, newly_enqueued)``。"""
    prompt = format_callback_prompt(job)
    try:
        from frago.server.services import workbench_queue

        receipt = workbench_queue.get_queue_delivery_receipt(job.caller_session_id)
        if job.job_id in (receipt.get("delivered_job_ids") or []):
            return None, True, False
        for existing in workbench_queue.list_queue(job.caller_session_id):
            if existing.get("job_id") == job.job_id:
                return str(existing.get("id") or "") or None, False, False
        item = workbench_queue.enqueue(
            job.caller_session_id,
            text=prompt.strip()[:_LIGHTWEIGHT_QUEUE_MAX_TEXT],
            prompt=prompt,
            cwd=job.caller_cwd,
            job_id=job.job_id,
            auto_schedule=False,
        )
        return str(item.get("id") or "") or None, False, True
    except Exception:
        return _lightweight_enqueue_callback_with_status(
            job.caller_session_id,
            prompt=prompt,
            job_id=job.job_id,
            cwd=job.caller_cwd,
        )


def _ensure_job_enqueued_idempotently(job: AsyncDispatchJob) -> tuple[str | None, bool]:
    """确保 ``job`` 对应的回传报文幂等进入发起方队列，返回 ``(item_id, already_delivered)``。"""
    item_id, already_delivered, _newly = _ensure_job_enqueued_idempotently_with_status(job)
    return item_id, already_delivered


def reconcile_recoverable_callback_deliveries(
    *,
    now_ts: float | None = None,
    max_jobs_per_pass: int = 50,
) -> dict[str, list[str]]:
    """巡检并自愈因瞬态故障滞留或 24h 内因瞬态故障误落 ``failed`` 的异步回传派发单。

    全程严格经 ``record_callback_delivery_outcome`` / ``finalize_dispatch_job`` 本体契约写盘，
    单派发单操作受 ``locked_file`` 保护，按 ``job_id`` 严格幂等去重：
    1. 发起方回执已确认 ``job_id`` 送达 -> 收敛为 ``delivered`` + 终态；
    2. ``delivery_state == "queued"`` 且已完成执行（``execution_completed_at`` 非空）且退避窗口已到 -> 确保幂等入队（已在队且无退避变更时快速跳过，不消耗变更配额）；
    3. ``delivery_state == "failed"`` 且非 ``superseded``、非 ``permanent``、``delivery_attempts <= 1``、
       ``delivery_error`` 属于瞬态故障且在 24h 恢复窗口内 -> 经受控恢复边 ``failed -> queued`` 放回排队并幂等入队。
    """
    now = float(now_ts) if now_ts is not None else time.time()
    summary: dict[str, list[str]] = {
        "finalized_delivered": [],
        "requeued_from_failed": [],
        "ensured_queued": [],
    }
    root = dispatch_store_dir()
    processed = 0
    for job_path, pre_job in _scan_dispatch_snapshot(root):
        if processed >= max_jobs_per_pass:
            break
        if (
            pre_job.status == "superseded"
            or not pre_job.caller_session_id
            or pre_job.delivery_state == "delivered"
        ):
            continue
        try:
            with locked_file(job_path, timeout_s=1.0):
                job = load_dispatch_job(job_path)
                if (
                    job is None
                    or job.status == "superseded"
                    or not job.caller_session_id
                    or job.delivery_state == "delivered"
                ):
                    continue

                delivered_jobs = _read_caller_delivered_job_ids(job.caller_session_id)
                if job.job_id in delivered_jobs:
                    if (
                        job.delivery_state == "failed"
                        and (job.delivery_failure_kind or "").strip().lower() == "permanent"
                    ):
                        logger.warning(
                            "Reconciling dispatch job %s marked failed(permanent) with "
                            "authoritative caller delivered_job_ids receipt",
                            job.job_id,
                        )
                    _converge_job_to_delivered_locked(
                        job.job_id,
                        exit_code=job.exit_code,
                        allow_from_failed_reason="Confirmed delivered in caller queue receipt",
                    )
                    summary["finalized_delivered"].append(job.job_id)
                    processed += 1
                    continue

                if job.delivery_state == "queued" and job.execution_completed_at and job.status != "delivering":
                    retry_ts = _parse_utc_ts(job.next_retry_at)
                    if retry_ts is not None and retry_ts > now:
                        continue
                    _item_id, already_deliv, newly_enqueued = (
                        _ensure_job_enqueued_idempotently_with_status(job)
                    )
                    if already_deliv:
                        _converge_job_to_delivered_locked(
                            job.job_id,
                            exit_code=job.exit_code,
                        )
                        summary["finalized_delivered"].append(job.job_id)
                        processed += 1
                    else:
                        cleared_retry = False
                        if job.next_retry_at is not None:
                            job.next_retry_at = None
                            save_dispatch_job(job)
                            cleared_retry = True
                        if newly_enqueued or cleared_retry:
                            summary["ensured_queued"].append(job.job_id)
                            processed += 1
                    continue

                if job.delivery_state == "failed":
                    if (job.delivery_failure_kind or "").strip().lower() == "permanent":
                        continue
                    if (getattr(job, "failure_kind", None) or "").strip().lower() == "permanent":
                        continue
                    if getattr(job, "reaped_at", None) or getattr(job, "reap_reason", None):
                        continue
                    ref_ts = _parse_utc_ts(
                        job.worker_finished_at
                        or job.execution_completed_at
                        or job.completed_at
                        or job.updated_at
                        or job.created_at
                    )
                    if ref_ts is None or (now - ref_ts) > RECOVERABLE_FAILED_WINDOW_SECONDS:
                        continue

                    salvage_enabled = os.environ.get("FRAGO_CALLBACK_REBOOT_SALVAGE", "1").strip().lower() not in {
                        "0",
                        "false",
                        "no",
                        "off",
                    }
                    cur_boot_epoch = get_host_boot_time_epoch()
                    cur_server_bid = current_server_boot_id()
                    boot_changed = has_host_rebooted_since(
                        getattr(job, "last_attempt_host_boot_epoch", None),
                        current_boot_epoch=cur_boot_epoch,
                    )
                    server_boot_changed = bool(
                        cur_server_bid
                        and getattr(job, "owner_boot_id", None)
                        and str(job.owner_boot_id).strip() != cur_server_bid
                    )
                    salvage_count = int(getattr(job, "reboot_salvage_count", 0) or 0)
                    legacy_single_attempt_ok = (
                        int(getattr(job, "delivery_attempts", 0) or 0) <= 1
                        and _is_transient_delivery_error(None, job.delivery_error)
                    )
                    cross_reboot_salvage_ok = (
                        salvage_enabled
                        and int(getattr(job, "exit_code", 0) or 0) == 0
                        and salvage_count < CALLBACK_MAX_REBOOT_SALVAGE_COUNT
                        and (
                            boot_changed
                            or server_boot_changed
                            or _is_transient_delivery_error(None, job.delivery_error)
                            or (job.delivery_failure_kind or "").strip().lower() == "transient"
                        )
                    )
                    if not (legacy_single_attempt_ok or cross_reboot_salvage_ok):
                        continue

                    recovery_reason = (
                        f"Cross-reboot/transient salvage #{salvage_count + 1} "
                        f"(boot_changed={boot_changed}, server_changed={server_boot_changed}): "
                        f"{job.delivery_error or 'transient_failure'}"
                    )
                    record_callback_delivery_outcome(
                        job.job_id,
                        from_state="failed",
                        to_state="queued",
                        reason=recovery_reason,
                        prior_delivery_state=job.delivery_state,
                        failure_kind="transient",
                        next_retry_at=None,
                    )
                    recovered = load_dispatch_job(job_path) or job
                    recovered.status = (
                        "delivering" if recovered.execution_completed_at else "running"
                    )
                    recovered.completed_at = None
                    recovered.execution_completed_at = recovered.execution_completed_at or _utc_now()
                    recovered.delivery_attempts = 0
                    recovered.active_retry_window_started_at = _utc_iso_from_ts(now)
                    if cur_boot_epoch is not None:
                        recovered.last_attempt_host_boot_epoch = cur_boot_epoch
                    recovered.reboot_salvage_count = salvage_count + 1
                    recovered.watcher_ownership = "server_adopted"
                    recovered.adopted_at = _utc_iso_from_ts(now)
                    if cur_server_bid:
                        recovered.owner_boot_id = cur_server_bid
                    save_dispatch_job(recovered)
                    if recovered.caller_session_id:
                        register_active_callback_caller(recovered.caller_session_id)

                    _item_id, already_deliv, _newly = (
                        _ensure_job_enqueued_idempotently_with_status(recovered)
                    )
                    if already_deliv:
                        _converge_job_to_delivered_locked(
                            recovered.job_id,
                            exit_code=recovered.exit_code,
                        )
                        summary["finalized_delivered"].append(recovered.job_id)
                    else:
                        summary["requeued_from_failed"].append(recovered.job_id)
                    processed += 1
        except ActionContractError as exc:
            logger.warning(
                "Callback delivery reconciliation skipped %s due to ontology contract error: %s",
                job_path.name,
                exc,
            )
        except Exception:
            logger.debug(
                "Callback delivery reconciliation failed for %s",
                job_path.name,
                exc_info=True,
            )
    return summary


def _utc_iso_from_ts(ts: float | None = None) -> str:
    if ts is None:
        return _utc_now()
    return datetime.fromtimestamp(float(ts), tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        from frago.session.service import _pid_is_alive

        return bool(_pid_is_alive(pid))
    except Exception:
        try:
            os.kill(pid, 0)
            return True
        except PermissionError:
            return True
        except OSError:
            return False


def _get_process_start_time(pid: int) -> float | None:
    """查询指定 PID 的进程启动时间戳（秒），用于防止 OS PID 复用误判存活。"""
    if pid <= 0 or sys.platform == "win32":
        return None
    try:
        proc = subprocess.run(
            ["ps", "-o", "lstart=", "-p", str(pid)],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
        raw = (proc.stdout or "").strip()
        if not raw:
            return None
        # macOS / Linux `ps -o lstart=` format: e.g. "Tue Dec 23 11:45:03 2026"
        parsed = datetime.strptime(raw, "%a %b %d %H:%M:%S %Y")
        return parsed.timestamp()
    except Exception:
        return None


def _is_watcher_alive(job: AsyncDispatchJob) -> bool:
    if getattr(job, "watcher_mode", None) == "server_loop":
        with contextlib.suppress(Exception):
            from frago.server.services.dispatch_runtime_service import (
                AsyncDispatchRuntimeService,
            )

            if AsyncDispatchRuntimeService.is_job_hosted(job.job_id):
                return True
            # 若当前就是记录的 server 进程但任务已不在事件循环活跃集中，判定 watcher 已结束
            if job.watcher_pid == os.getpid() and AsyncDispatchRuntimeService.is_active_runtime():
                return False
    wpid = getattr(job, "watcher_pid", None)
    if not (isinstance(wpid, int) and wpid > 0):
        return False
    if not _is_pid_alive(wpid):
        return False
    recorded_start = getattr(job, "watcher_started_at", None)
    if isinstance(recorded_start, int | float) and recorded_start > 0:
        actual_start = _get_process_start_time(wpid)
        # 若当前占有该 PID 的进程启动时刻晚于原 watcher 启动时刻 > 5s，说明 PID 已被 OS 复用
        if actual_start is not None and (actual_start - float(recorded_start)) > 5.0:
            return False
    return True


def _is_target_session_alive(target_session_id: str) -> bool:
    tid = (target_session_id or "").strip()
    if not tid:
        return False
    if _is_resident_interactive_alive(tid):
        return True
    with contextlib.suppress(Exception):
        from frago.server.services import workbench_queue

        if workbench_queue.is_session_busy(tid):
            return True
    with contextlib.suppress(Exception):
        from frago.session.service import get_default_session_service

        proc = get_default_session_service().get_session_process(tid)
        if (
            proc is not None
            and isinstance(getattr(proc, "pid", None), int)
            and proc.pid > 0
            and _is_pid_alive(proc.pid)
        ):
            return True
    return False


def _probe_caller_reachability(
    caller_session_id: str,
    *,
    records: Sequence[Any] | None = None,
) -> tuple[bool, bool, bool]:
    """探测发起方会话可达性，返回 ``(caller_alive, caller_reachable, caller_permanently_gone)``。

    硬约束：普通关闭网页标签页、切换视图或会话休眠时，只要会话转录/记录在磁盘完好可恢复打开，
    ``caller_reachable`` 必为 ``True``、``caller_permanently_gone`` 必为 ``False``。
    仅当确认无存活进程且物理会话文件/记录已不存在（永久销毁不可寻址）时才判为永久不可达。
    """
    sid = (caller_session_id or "").strip()
    if not sid:
        return False, False, True

    caller_alive = _is_resident_interactive_alive(sid)
    if not caller_alive:
        with contextlib.suppress(Exception):
            from frago.server.services import workbench_queue

            if workbench_queue.is_session_busy(sid):
                caller_alive = True
    if not caller_alive:
        with contextlib.suppress(Exception):
            from frago.server.services.ui_session_runner import get_runner

            pooled = get_runner()._pool.peek(sid)
            if pooled is not None and getattr(pooled, "status", None) in ("busy", "idle", "ready"):
                caller_alive = True
    if not caller_alive:
        with contextlib.suppress(Exception):
            from frago.session.service import get_default_session_service

            proc = get_default_session_service().get_session_process(sid)
            if (
                proc is not None
                and isinstance(getattr(proc, "pid", None), int)
                and proc.pid > 0
                and _is_pid_alive(proc.pid)
            ):
                caller_alive = True

    if caller_alive:
        return True, True, False

    if records is not None and len(records) > 0:
        return False, True, False

    has_disk_session = False
    with contextlib.suppress(Exception):
        from frago.session import record_reader

        loc = record_reader.locate_session_file(sid)
        if loc is not None and loc.exists():
            has_disk_session = True
        if not has_disk_session:
            family = record_reader.detect_family(sid)
            if family == "opencode":
                from frago.session import opencode_store

                if opencode_store.session_exists(sid):
                    has_disk_session = True
            elif family == "coreagent":
                from frago.session import coreagent_store

                if coreagent_store.find_session_file(sid) is not None:
                    has_disk_session = True
        if not has_disk_session:
            tail_recs = record_reader.read_records(sid, tail=True, limit=1)
            if tail_recs:
                has_disk_session = True

    if has_disk_session:
        return False, True, False

    return False, False, True


_LEGACY_CALLBACK_TAG_JOB_ID_RE = re.compile(
    r'<frago-async-callback\b[^>]*\bjob_id=(?:"([^"]+)"|\'([^\']+)\')'
)


def _extract_callback_job_id_from_queue_item(item: Mapping[str, Any]) -> str | None:
    """从 ``workbench-queue.json`` 条目提取结构化或旧格式 ``<frago-async-callback job_id="...">``。"""
    raw_jid = item.get("job_id")
    if isinstance(raw_jid, str) and raw_jid.strip():
        return raw_jid.strip()
    for field in ("prompt", "text"):
        val = item.get(field)
        if isinstance(val, str) and "<frago-async-callback" in val:
            m = _LEGACY_CALLBACK_TAG_JOB_ID_RE.search(val)
            if m:
                jid = (m.group(1) or m.group(2) or "").strip()
                if jid:
                    return jid
    return None


def callback_inbox_owned_job_ids(caller_session_id: str, *, readonly: bool = False) -> set[str]:
    """返回发起方当前由 ``CallbackInbox`` 接管（``delivering`` 且 ``queued/delivering``）的 ``job_id`` 集合。"""
    sid = (caller_session_id or "").strip()
    if not sid:
        return set()
    return {
        j.job_id
        for j in list_callback_inbox_jobs(sid, states=("queued", "delivering"), readonly=readonly)
        if j.job_id
    }


def strip_callback_inbox_owned_queue_items(
    caller_session_id: str,
    *,
    inbox_job_ids: set[str] | None = None,
) -> list[str]:
    """从 ``workbench-queue.json`` 剥离已由 ``CallbackInbox`` 接管的同 ``job_id`` 旧格式自阻塞回执项。

    严格保留真实人类 ``Next Task``（无匹配 ``job_id``）及未接管队列项与原有 FIFO 顺序。
    """
    sid = (caller_session_id or "").strip()
    if not sid:
        return []
    owned_ids = (
        inbox_job_ids if inbox_job_ids is not None else callback_inbox_owned_job_ids(sid)
    )
    if not owned_ids:
        return []

    removed_ids: list[str] = []
    try:
        from frago.server.services import workbench_queue

        raw_items = workbench_queue.list_raw_queue(sid)
        for it in raw_items:
            jid = _extract_callback_job_id_from_queue_item(it)
            if jid and jid in owned_ids and it.get("id"):
                removed_ids.append(str(it["id"]))
        for item_id in removed_ids:
            workbench_queue.remove_item(sid, item_id)
        return removed_ids
    except Exception:
        pass

    with contextlib.suppress(Exception):
        directory = _lightweight_queue_dir(sid)
        q_path = directory / "workbench-queue.json"
        if not q_path.is_file():
            return []
        with locked_file(q_path, timeout_s=10.0, exclusive=True):
            raw = json.loads(q_path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict) or not isinstance(raw.get("items"), list):
                return []
            kept: list[Any] = []
            for it in raw["items"]:
                if isinstance(it, dict):
                    jid = _extract_callback_job_id_from_queue_item(it)
                    if jid and jid in owned_ids:
                        removed_ids.append(str(it.get("id") or jid))
                        continue
                kept.append(it)
            if removed_ids:
                tmp = q_path.with_name(
                    f"workbench-queue.json.tmp{os.getpid()}.{uuid.uuid4().hex[:6]}"
                )
                tmp.write_text(
                    json.dumps(
                        {"version": raw.get("version", 1), "items": kept},
                        ensure_ascii=False,
                        indent=2,
                    ),
                    encoding="utf-8",
                )
                os.replace(tmp, q_path)
    return removed_ids


def filter_human_next_task_items(
    caller_session_id: str,
    items: Sequence[Mapping[str, Any]],
    *,
    strip_disk: bool = True,
) -> list[dict[str, Any]]:
    """过滤掉 ``workbench-queue.json`` 中同 ``job_id`` 的 ``CallbackInbox`` 自阻塞项，仅保留真实人类 Next Task。"""
    if not items:
        return []
    sid = (caller_session_id or "").strip()
    if not sid:
        return [dict(it) for it in items]
    item_jids = [_extract_callback_job_id_from_queue_item(it) for it in items]
    if not any(item_jids):
        return [dict(it) for it in items]
    owned_ids = callback_inbox_owned_job_ids(sid, readonly=not strip_disk)
    if not owned_ids:
        return [dict(it) for it in items]
    if strip_disk:
        with contextlib.suppress(Exception):
            strip_callback_inbox_owned_queue_items(sid, inbox_job_ids=owned_ids)
    filtered: list[dict[str, Any]] = []
    for it, jid in zip(items, item_jids, strict=True):
        if jid and jid in owned_ids:
            continue
        filtered.append(dict(it))
    return filtered


def compute_caller_wait_disposition(
    caller_session_id: str,
    *,
    records: Sequence[Any] | None = None,
    blocked_reason_override: str | None = None,
) -> tuple[str, bool, bool]:
    """计算发起方会话当前 ``CallbackWaitDisposition``（六态），并返回 ``(disposition, caller_alive, caller_permanently_gone)``。"""
    caller_alive, caller_reachable, caller_permanently_gone = _probe_caller_reachability(
        caller_session_id,
        records=records,
    )
    if not caller_reachable:
        return (
            compute_callback_wait_disposition(None, caller_reachable=False),
            caller_alive,
            caller_permanently_gone,
        )

    if blocked_reason_override is not None:
        reason = blocked_reason_override.strip().lower()
        if reason == "caller_unreachable":
            return (
                compute_callback_wait_disposition(None, caller_reachable=False),
                caller_alive,
                True,
            )
        if reason == "eligible":
            return (
                compute_callback_wait_disposition(None, caller_reachable=True),
                caller_alive,
                caller_permanently_gone,
            )
        return (
            compute_callback_wait_disposition(reason, caller_reachable=True),
            caller_alive,
            caller_permanently_gone,
        )

    blocked_by_card = False
    has_human_next_task = False
    is_busy = False
    not_stopped = False
    try:
        from frago.server.services import workbench_queue
        from frago.session import record_reader

        recs = records
        if recs is None:
            with contextlib.suppress(Exception):
                recs = record_reader.read_records(caller_session_id, tail=True, limit=200)
        recs = recs or []

        blocked_by_card = workbench_queue.has_interactive_card_in_tail_turns(
            recs, window=workbench_queue.TAIL_TURN_WINDOW
        )
        human_items = filter_human_next_task_items(
            caller_session_id,
            workbench_queue.list_queue(caller_session_id),
            strip_disk=True,
        )
        has_human_next_task = len(human_items) > 0
        directory = workbench_queue.queue_dir(caller_session_id)
        persisted_state = workbench_queue._read_queue_state(directory)
        is_busy = workbench_queue._is_cross_process_injecting(
            caller_session_id, persisted_state
        ) or workbench_queue.is_session_busy(caller_session_id)
        not_stopped = bool(recs) and workbench_queue.detect_stop_turn_id(recs) is None
    except Exception:
        # 轻量钩子上下文兜底：直接检查磁盘上的 Next Task 队列并剥离同 job_id 遗留自阻塞项
        with contextlib.suppress(Exception):
            q_path = _lightweight_queue_dir(caller_session_id) / "workbench-queue.json"
            if q_path.is_file():
                raw = json.loads(q_path.read_text(encoding="utf-8"))
                raw_items = raw.get("items") if isinstance(raw, dict) else None
                if isinstance(raw_items, list) and raw_items:
                    human_items = filter_human_next_task_items(
                        caller_session_id,
                        [it for it in raw_items if isinstance(it, dict)],
                        strip_disk=True,
                    )
                    if human_items:
                        has_human_next_task = True

    blocked_reason: str | None = None
    if blocked_by_card:
        blocked_reason = "blocked_by_card"
    elif has_human_next_task:
        blocked_reason = "human_queue_pending"
    elif is_busy:
        blocked_reason = "session_busy"
    elif not_stopped:
        blocked_reason = "not_stopped"

    disp = compute_callback_wait_disposition(
        blocked_reason,
        caller_reachable=caller_reachable,
    )
    return disp, caller_alive, caller_permanently_gone


def _apply_wait_disposition_fields_locked(
    job: AsyncDispatchJob,
    disposition: str,
    *,
    now_iso: str,
    increment_unreachable_scan: bool = False,
) -> bool:
    """在持锁的 ``job`` 上懒更新 ``wait_disposition`` 与单调 ``first_eligible_at``；返回是否发生变更。"""
    if (job.status or "").strip().lower() != "delivering":
        return False
    if (getattr(job, "delivery_state", "queued") or "queued").strip().lower() not in (
        "queued",
        "delivering",
    ):
        return False
    if disposition not in CALLBACK_WAIT_DISPOSITIONS:
        return False

    changed = False
    if getattr(job, "wait_disposition", None) != disposition:
        job.wait_disposition = disposition
        changed = True
    if disposition == "eligible" and not getattr(job, "first_eligible_at", None):
        job.first_eligible_at = now_iso
        changed = True
    if disposition == "caller_unreachable":
        if not getattr(job, "unreachable_since", None):
            job.unreachable_since = now_iso
            changed = True
        if increment_unreachable_scan:
            job.unreachable_scan_count = int(getattr(job, "unreachable_scan_count", 0) or 0) + 1
            changed = True
    else:
        if getattr(job, "unreachable_since", None) is not None:
            job.unreachable_since = None
            changed = True
        if int(getattr(job, "unreachable_scan_count", 0) or 0) != 0:
            job.unreachable_scan_count = 0
            changed = True
    return changed


def refresh_caller_jobs_wait_disposition(
    caller_session_id: str,
    *,
    disposition: str | None = None,
    blocked_reason: str | None = None,
    now_ts: float | None = None,
    increment_unreachable_scan: bool = False,
) -> list[str]:
    """懒更新指定发起方待投递回执单的 ``wait_disposition``（仅字段变更时原子写盘）。"""
    sid = (caller_session_id or "").strip()
    if not sid:
        return []
    jobs = list_callback_inbox_jobs(sid, states=("queued",))
    if not jobs:
        return []

    resolved_disp = disposition
    if resolved_disp is None:
        resolved_disp, _, _ = compute_caller_wait_disposition(
            sid,
            blocked_reason_override=blocked_reason,
        )
    if resolved_disp not in CALLBACK_WAIT_DISPOSITIONS:
        return []

    now_iso = _utc_iso_from_ts(now_ts)
    updated_ids: list[str] = []
    for item in jobs:
        job_path = dispatch_store_dir() / f"{item.job_id}.json"
        with locked_file(job_path, timeout_s=1.0):
            disk_job = load_dispatch_job(job_path)
            if disk_job is None:
                continue
            if _apply_wait_disposition_fields_locked(
                disk_job,
                resolved_disp,
                now_iso=now_iso,
                increment_unreachable_scan=increment_unreachable_scan,
            ):
                save_dispatch_job(disk_job)
                updated_ids.append(disk_job.job_id)
    return updated_ids


def _try_salvage_completed_orphan_target(
    job: AsyncDispatchJob,
    *,
    now_ts: float | None = None,
) -> bool:
    """Type A 打捞优先护栏：若目标会话实际已完成并有实质性输出，打捞转正为 ``delivering/queued``。"""
    tid = (job.target_session_id or "").strip()
    if not tid:
        return False

    transcript_done = False
    ont_completed = False
    with contextlib.suppress(Exception):
        from frago.session import record_reader, transcript_completion

        loc = record_reader.locate_session_file(tid)
        if loc is not None and loc.is_file():
            verdict = transcript_completion.evaluate_file(loc)
            if verdict is not None and verdict.done:
                transcript_done = True
    with contextlib.suppress(Exception):
        from frago.session.service import get_default_session_service

        rec = get_default_session_service().get_session(tid)
        if rec is not None and (getattr(rec, "lifecycle_state", None) or "").lower() == "completed":
            ont_completed = True

    output = (job.output or "").strip()
    if not output:
        with contextlib.suppress(Exception):
            extracted = _extract_latest_assistant_output(tid)
            if extracted and extracted.strip():
                output = extracted.strip()

    has_completion_signal = (
        bool(job.execution_completed_at)
        or transcript_done
        or ont_completed
        or (bool(job.output and job.output.strip()) and int(getattr(job, "exit_code", 0) or 0) == 0)
    )
    if not (has_completion_signal and bool(output)):
        return False

    now_iso = _utc_iso_from_ts(now_ts)
    job.output = output
    job.worker_finished_at = job.worker_finished_at or now_iso
    job.execution_completed_at = job.execution_completed_at or now_iso
    job.status = "delivering"
    job.delivery_state = "queued"
    job.completed_at = None
    save_dispatch_job(job)
    if job.caller_session_id:
        register_active_callback_caller(job.caller_session_id)
    return True


@ontological_action(_ADOPT_ORPHAN_DISPATCH_WATCHER_CONTRACT)
def adopt_orphan_dispatch_watcher(
    job_id: str,
    new_owner_boot_id: str,
    prior_job_status: str,  # noqa: ARG001 — verified by Ring 3 contract
    prior_delivery_state: str,  # noqa: ARG001 — verified by Ring 3 contract
    reason: str = "watcher_dead_server_adopted",
) -> dict[str, Any]:
    """Ring 3 action: transition an orphan-watcher dispatch job to ``server_adopted`` ownership."""
    job_path = dispatch_store_dir() / f"{job_id}.json"
    clean_boot = str(new_owner_boot_id or "").strip()
    now_iso = _utc_now()
    caller_sid = ""
    with locked_file(job_path):
        job = load_dispatch_job(job_path)
        if job is None:
            raise ActionContractError(
                f"Dispatch job '{job_id}' does not exist; cannot adopt watcher."
            )
        disk_status = (job.status or "").strip().lower()
        disk_ds = (getattr(job, "delivery_state", "queued") or "queued").strip().lower()
        if disk_ds == "delivered" or disk_status in ("completed", "failed", "superseded", "cancelled"):
            raise ActionContractError(
                f"Dispatch job '{job_id}' is already terminal/delivered on disk; refusing to adopt."
            )
        job.watcher_ownership = "server_adopted"
        job.owner_boot_id = clean_boot
        job.adopted_at = now_iso
        job.watcher_pid = None
        caller_sid = (job.caller_session_id or "").strip()
        save_dispatch_job(job)

    if caller_sid and disk_status == "delivering":
        with contextlib.suppress(Exception):
            register_active_callback_caller(caller_sid)
    return {
        "job_id": job_id,
        "watcher_ownership": "server_adopted",
        "owner_boot_id": clean_boot,
        "adopted_at": now_iso,
        "reason": reason,
        "status": disk_status,
        "delivery_state": disk_ds,
    }


@ontological_action(_REAP_ORPHAN_DISPATCH_JOB_CONTRACT)
def reap_orphan_dispatch_job(
    job_id: str,
    reap_reason: str,
    reap_trigger: str,
    prior_job_status: str,  # noqa: ARG001 — 契约谓词校验已持久化态
    prior_delivery_state: str,  # noqa: ARG001 — 契约谓词校验已持久化态
    *,
    prior_wait_disposition: str | None = None,
    watcher_alive: bool = False,  # noqa: ARG001
    target_session_alive: bool = False,  # noqa: ARG001
    caller_alive: bool = False,  # noqa: ARG001
    caller_permanently_gone: bool = False,  # noqa: ARG001
    redelivery_attempted: bool = False,  # noqa: ARG001
    elapsed_since_update_s: float = 0.0,
    elapsed_since_create_s: float = 0.0,  # noqa: ARG001
    elapsed_unreachable_s: float = 0.0,  # noqa: ARG001
    consecutive_unreachable_scans: int = 0,  # noqa: ARG001
    grace_s: float = CALLBACK_ORPHAN_RUNNING_GRACE_S,
) -> dict[str, Any]:
    """挂载 Ring 3 ``reap_orphan_dispatch_job`` 契约护栏的孤儿异步派发受控回收动作。"""
    job_path = dispatch_store_dir() / f"{job_id}.json"
    caller_sid = ""
    audit_result: dict[str, Any] = {}
    with locked_file(job_path):
        job = load_dispatch_job(job_path)
        if job is None:
            raise ActionContractError(
                f"Dispatch job '{job_id}' does not exist; cannot reap."
            )
        disk_status = (job.status or "").strip().lower()
        disk_ds = (getattr(job, "delivery_state", "queued") or "queued").strip().lower()
        disk_wd = getattr(job, "wait_disposition", None)

        if disk_ds == "delivered" or disk_status in (
            "completed",
            "failed",
            "superseded",
            "cancelled",
        ):
            raise ActionContractError(
                f"Dispatch job '{job_id}' is already terminal/delivered on disk "
                f"(status='{disk_status}', delivery_state='{disk_ds}'); refusing to reap."
            )
        if (
            reap_reason != "orphan_delivering_watcher_dead"
            and disk_wd in CALLBACK_LEGITIMATE_WAIT_DISPOSITIONS
        ):
            raise ActionContractError(
                f"Dispatch job '{job_id}' is in legitimate wait_disposition '{disk_wd}'; "
                f"refusing to reap."
            )
        if reap_reason == "orphan_watcher_dead":
            if disk_status not in ("pending", "running"):
                raise ActionContractError(
                    f"Dispatch job '{job_id}' status is '{disk_status}' on disk; "
                    f"expected pending/running for orphan_watcher_dead."
                )
        elif (
            reap_reason == "orphan_caller_unreachable"
            and (
                disk_status != "delivering"
                or disk_ds != "queued"
                or disk_wd != "caller_unreachable"
            )
        ):
            raise ActionContractError(
                f"Dispatch job '{job_id}' disk state "
                f"(status='{disk_status}', delivery_state='{disk_ds}', wait_disposition='{disk_wd}') "
                f"does not match orphan_caller_unreachable requirements."
            )
        elif (
            reap_reason == "orphan_delivering_watcher_dead"
            and (disk_status != "delivering" or disk_ds != "queued")
        ):
            raise ActionContractError(
                f"Dispatch job '{job_id}' disk state "
                f"(status='{disk_status}', delivery_state='{disk_ds}') "
                f"does not match orphan_delivering_watcher_dead requirements."
            )

        now_iso = _utc_now()
        job.prior_job_status = disk_status
        job.prior_delivery_state = disk_ds
        if disk_wd is not None:
            job.prior_wait_disposition = disk_wd
        elif prior_wait_disposition is not None:
            job.prior_wait_disposition = prior_wait_disposition
        job.wait_disposition = None
        job.status = "failed"
        job.delivery_state = "failed"
        job.failure_kind = "permanent"
        job.delivery_failure_kind = "permanent"
        job.next_retry_at = None
        job.completed_at = job.completed_at or now_iso
        job.reaped_at = now_iso
        job.reap_reason = reap_reason
        job.reap_trigger = reap_trigger
        job.watcher_ownership = "orphan_reaped"
        job.elapsed_since_update_s = round(float(elapsed_since_update_s), 3)
        job.grace_s = float(grace_s)
        if not job.error:
            job.error = f"Reaped orphan dispatch job ({reap_reason}, trigger={reap_trigger})"
        if not job.delivery_error:
            job.delivery_error = f"Orphan callback reaped permanently ({reap_reason})"
        caller_sid = (job.caller_session_id or "").strip()
        save_dispatch_job(job)
        audit_result = {
            "job_id": job.job_id,
            "status": job.status,
            "delivery_state": job.delivery_state,
            "failure_kind": job.failure_kind,
            "delivery_failure_kind": job.delivery_failure_kind,
            "reaped_at": job.reaped_at,
            "reap_reason": job.reap_reason,
            "reap_trigger": job.reap_trigger,
            "prior_job_status": job.prior_job_status,
            "prior_delivery_state": job.prior_delivery_state,
            "prior_wait_disposition": job.prior_wait_disposition,
            "elapsed_since_update_s": job.elapsed_since_update_s,
            "grace_s": job.grace_s,
        }

    if caller_sid:
        with contextlib.suppress(Exception):
            _refresh_caller_callback_index(caller_sid)
        notify_dispatch_updated(caller_sid, job_id=job_id)
    return audit_result


def reconcile_callback_ledger_and_orphans(
    *,
    trigger: str = "periodic_reconcile",
    now_ts: float | None = None,
    max_jobs_per_pass: int = 200,
) -> dict[str, Any]:
    """全量回调账本与孤儿异步派发对账（启动期 + 60s 周期对账）。

    职责：
    1. 对账并自愈 ``.active-callback-callers.json``（先补漏、末位安全修剪空调用方）；
    2. 对卡滞 ``delivery_state == "delivering"`` 执行超时恢复；
    3. 懒更新 ``wait_disposition`` 与单调 ``first_eligible_at``（仅变化时原子写盘）；
    4. Type A（``pending``/``running`` 300s 孤儿）执行打捞优先，失败则受控回收为永久 ``failed``；
    5. Type B（``delivering/queued`` + ``caller_unreachable`` 1800s 且连续 >=2 次探测确认）受控回收；
    6. 所有回收均先完成盘外探针，再在 ``locked_file`` 内二次读盘核验后经 ``reap_orphan_dispatch_job`` 落盘。
    """
    now = float(now_ts) if now_ts is not None else time.time()
    now_iso = _utc_iso_from_ts(now)
    summary: dict[str, Any] = {
        "trigger": trigger,
        "recovered_stale_delivering": [],
        "updated_dispositions": [],
        "salvaged": [],
        "adopted_running": [],
        "adopted_delivering": [],
        "finalized_exhausted": [],
        "redelivered_type_b": [],
        "reaped_type_a": [],
        "reaped_type_b": [],
        "active_callers_healed": 0,
        "active_callers_pruned": 0,
    }
    cur_server_boot_id = current_server_boot_id() or f"server-{os.getpid()}"

    # 1. 先记录初始索引快照，再合并磁盘活跃调用方并恢复卡死在 delivering 超过阈值的回执
    initial_callers, initial_seeded = _read_active_callback_callers_raw()
    active_callers = set(initial_callers) | _rebuild_active_callback_callers()
    for cid in sorted(active_callers):
        with contextlib.suppress(Exception):
            rec = recover_stale_delivering_callbacks(cid, now_ts=now)
            if rec:
                summary["recovered_stale_delivering"].extend(rec)

    root = dispatch_store_dir()
    caller_probe_cache: dict[str, tuple[str, bool, bool]] = {}

    snapshot_jobs = _scan_dispatch_snapshot(root)
    non_terminal_candidates: list[tuple[Path, AsyncDispatchJob]] = []
    for job_path, pre_job in snapshot_jobs:
        pre_status = (pre_job.status or "").strip().lower()
        pre_ds = (getattr(pre_job, "delivery_state", "queued") or "queued").strip().lower()
        if pre_ds == "delivered" or pre_status in (
            "completed",
            "failed",
            "superseded",
            "cancelled",
        ):
            continue
        non_terminal_candidates.append((job_path, pre_job))

    def _reconcile_priority_key(entry: tuple[Path, AsyncDispatchJob]) -> tuple[int, str, str]:
        _path, j = entry
        st = (j.status or "").strip().lower()
        cid = (j.caller_session_id or "").strip()
        if st == "delivering":
            tier = 0 if cid in active_callers else 1
        elif st in ("pending", "running"):
            tier = 2
        else:
            tier = 3
        ts_key = j.updated_at or j.created_at or ""
        return (tier, ts_key, j.job_id)

    non_terminal_candidates.sort(key=_reconcile_priority_key)
    if max_jobs_per_pass >= 0:
        non_terminal_candidates = non_terminal_candidates[:max_jobs_per_pass]

    for job_path, pre_job in non_terminal_candidates:
        try:
            pre_status = (pre_job.status or "").strip().lower()
            pre_ds = (getattr(pre_job, "delivery_state", "queued") or "queued").strip().lower()

            # 在锁外先做可能较慢的进程/会话探针，随后进锁二次读盘确认
            watcher_alive = False
            target_alive = False
            caller_disp: str | None = None
            caller_alive = False
            caller_gone = False
            if pre_status in ("pending", "running"):
                watcher_alive = _is_watcher_alive(pre_job)
                target_alive = _is_target_session_alive(pre_job.target_session_id)
            elif pre_status == "delivering" and pre_ds == "queued":
                watcher_alive = _is_watcher_alive(pre_job)
                cid = (pre_job.caller_session_id or "").strip()
                if cid:
                    cached = caller_probe_cache.get(cid)
                    if cached is None:
                        cached = compute_caller_wait_disposition(cid)
                        caller_probe_cache[cid] = cached
                    caller_disp, caller_alive, caller_gone = cached

            with locked_file(job_path, timeout_s=1.0):
                job = load_dispatch_job(job_path)
                if job is None:
                    continue
                cur_status = (job.status or "").strip().lower()
                cur_ds = (getattr(job, "delivery_state", "queued") or "queued").strip().lower()
                if cur_ds == "delivered" or cur_status in (
                    "completed",
                    "failed",
                    "superseded",
                    "cancelled",
                ):
                    continue

                if cur_status == "queued":
                    # Resource-boundary waiting queue is a legitimate wait state; never reap as orphan.
                    continue

                if cur_status in ("pending", "running"):
                    dequeued_ts = _parse_utc_ts(getattr(job, "dequeued_at", None))
                    started_ts = getattr(job, "started_at", None)
                    updated_ts = (
                        _parse_utc_ts(job.updated_at) or _parse_utc_ts(job.created_at) or now
                    )
                    # Queue wait duration MUST NOT count toward execution orphan grace.
                    active_origin_ts = max(
                        t
                        for t in (
                            _parse_utc_ts(job.created_at) or updated_ts,
                            dequeued_ts or 0.0,
                            float(started_ts) if isinstance(started_ts, (int, float)) else 0.0,
                        )
                    )
                    elapsed_update = max(0.0, now - updated_ts)
                    elapsed_create = max(0.0, now - active_origin_ts)
                    job_owner_boot = (getattr(job, "owner_boot_id", None) or "").strip()
                    cross_restart_owner = bool(job_owner_boot and job_owner_boot != cur_server_boot_id)

                    # Top-3 Root Cause 4: dead watcher or cross-restart running job with live target ->
                    # adopt under current server ownership instead of leaving unowned or prematurely reaping.
                    if not watcher_alive and target_alive:
                        if (
                            getattr(job, "watcher_ownership", "watcher_owned") != "server_adopted"
                            or cross_restart_owner
                        ):
                            adopt_orphan_dispatch_watcher(
                                job.job_id,
                                new_owner_boot_id=cur_server_boot_id,
                                prior_job_status=cur_status,
                                prior_delivery_state=cur_ds,
                                reason="running_target_alive_watcher_dead_adopted",
                            )
                            summary["adopted_running"].append(job.job_id)
                        continue

                    # Dead watcher & dead target: try salvaging completed target output immediately
                    # if cross-restart OR past grace window (300s / 600s); reap cleanly if no output.
                    should_salvage_or_reap = (
                        not watcher_alive
                        and not target_alive
                        and (
                            (
                                elapsed_update >= CALLBACK_ORPHAN_RUNNING_GRACE_S
                                and elapsed_create >= CALLBACK_ORPHAN_RUNNING_GRACE_S
                            )
                            or cross_restart_owner
                        )
                    )
                    if should_salvage_or_reap:
                        if _try_salvage_completed_orphan_target(job, now_ts=now):
                            adopt_orphan_dispatch_watcher(
                                job.job_id,
                                new_owner_boot_id=cur_server_boot_id,
                                prior_job_status="delivering",
                                prior_delivery_state="queued",
                                reason="salvaged_completed_orphan_target",
                            )
                            summary["salvaged"].append(job.job_id)
                            salvaged_cid = (job.caller_session_id or "").strip()
                            if salvaged_cid:
                                cached = caller_probe_cache.get(salvaged_cid)
                                if cached is None:
                                    cached = compute_caller_wait_disposition(salvaged_cid)
                                    caller_probe_cache[salvaged_cid] = cached
                                s_disp, _, _ = cached
                                if _apply_wait_disposition_fields_locked(
                                    job,
                                    s_disp,
                                    now_iso=now_iso,
                                    increment_unreachable_scan=True,
                                ):
                                    save_dispatch_job(job)
                                    summary["updated_dispositions"].append(job.job_id)
                            continue

                        if (
                            elapsed_update >= CALLBACK_ORPHAN_RUNNING_GRACE_S
                            and elapsed_create >= CALLBACK_ORPHAN_RUNNING_GRACE_S
                        ):
                            reap_orphan_dispatch_job(
                                job.job_id,
                                reap_reason="orphan_watcher_dead",
                                reap_trigger=trigger,
                                prior_job_status=cur_status,
                                prior_delivery_state=cur_ds,
                                prior_wait_disposition=getattr(job, "wait_disposition", None),
                                watcher_alive=watcher_alive,
                                target_session_alive=target_alive,
                                elapsed_since_update_s=elapsed_update,
                                elapsed_since_create_s=elapsed_create,
                                grace_s=CALLBACK_ORPHAN_RUNNING_GRACE_S,
                            )
                            summary["reaped_type_a"].append(job.job_id)
                    continue

                if cur_status == "delivering" and cur_ds == "failed":
                    # Top-3 exit_code == 0 protection: keep transient-failed completed jobs
                    # in status="delivering" for 24h salvage & hook_piggyback ride-along.
                    if _is_salvageable_transient_failed_job(job, now_ts=now):
                        continue
                    if not job.failure_kind:
                        job.failure_kind = "permanent"
                    if not job.delivery_failure_kind:
                        job.delivery_failure_kind = job.failure_kind
                    if not job.error:
                        job.error = (
                            job.delivery_error
                            or "Callback delivery permanently failed (callback_delivery_exhausted)"
                        )
                    save_dispatch_job(job)
                    finalize_dispatch_job(
                        job.job_id,
                        exit_code=job.exit_code,
                        delivery_state="failed",
                        job_status="failed",
                        prior_delivery_state="failed",
                    )
                    summary["finalized_exhausted"].append(job.job_id)
                    continue

                if cur_status == "delivering" and cur_ds == "queued":
                    # WP-2 孤儿豁免与继任重定向：若旧代已被衔接至活跃继任代（或正在认领新代），
                    # 严禁按 orphan_caller_unreachable 销毁派单。
                    eff_cid, pending_claim, redirected = _maybe_redirect_callback_job_locked(job)
                    if redirected:
                        save_dispatch_job(job)
                        register_active_callback_caller(eff_cid)
                        cid = eff_cid
                        cached = caller_probe_cache.get(cid)
                        if cached is None:
                            cached = compute_caller_wait_disposition(cid)
                            caller_probe_cache[cid] = cached
                        caller_disp, caller_alive, caller_gone = cached
                        summary.setdefault("redirected", []).append(job.job_id)
                    elif pending_claim:
                        continue
                    else:
                        cid = (job.caller_session_id or "").strip()
                        if cid and caller_disp is None:
                            cached = caller_probe_cache.get(cid)
                            if cached is None:
                                cached = compute_caller_wait_disposition(cid)
                                caller_probe_cache[cid] = cached
                            caller_disp, caller_alive, caller_gone = cached

                    if caller_disp is not None and _apply_wait_disposition_fields_locked(
                        job,
                        caller_disp,
                        now_iso=now_iso,
                        increment_unreachable_scan=True,
                    ):
                        save_dispatch_job(job)
                        summary["updated_dispositions"].append(job.job_id)

                    reaped_b = False
                    if (
                        getattr(job, "wait_disposition", None) == "caller_unreachable"
                        and not caller_alive
                        and caller_gone
                    ):
                        unreach_ts = _parse_utc_ts(getattr(job, "unreachable_since", None)) or now
                        elapsed_unreach = max(0.0, now - unreach_ts)
                        scans = int(getattr(job, "unreachable_scan_count", 0) or 0)
                        updated_ts = (
                            _parse_utc_ts(job.updated_at) or _parse_utc_ts(job.created_at) or now
                        )
                        elapsed_update = max(0.0, now - updated_ts)
                        if (
                            elapsed_unreach >= CALLBACK_ORPHAN_DELIVERING_UNREACHABLE_GRACE_S
                            and scans >= CALLBACK_ORPHAN_MIN_UNREACHABLE_SCANS
                        ):
                            reap_orphan_dispatch_job(
                                job.job_id,
                                reap_reason="orphan_caller_unreachable",
                                reap_trigger=trigger,
                                prior_job_status=cur_status,
                                prior_delivery_state=cur_ds,
                                prior_wait_disposition=job.wait_disposition,
                                caller_alive=caller_alive,
                                caller_permanently_gone=caller_gone,
                                elapsed_since_update_s=elapsed_update,
                                elapsed_unreachable_s=elapsed_unreach,
                                consecutive_unreachable_scans=scans,
                                grace_s=CALLBACK_ORPHAN_DELIVERING_UNREACHABLE_GRACE_S,
                            )
                            summary["reaped_type_b"].append(job.job_id)
                            reaped_b = True

                    if not reaped_b and not watcher_alive:
                        delivered_jobs = _read_caller_delivered_job_ids(cid) if cid else set()
                        if job.job_id in delivered_jobs:
                            _converge_job_to_delivered_locked(
                                job.job_id,
                                exit_code=job.exit_code,
                                allow_from_failed_reason="Confirmed delivered in caller queue receipt",
                            )
                            summary["redelivered_type_b"].append(job.job_id)
                            continue

                        cur_wd = getattr(job, "wait_disposition", None)
                        ref_ts = (
                            _parse_utc_ts(job.worker_finished_at)
                            or _parse_utc_ts(job.execution_completed_at)
                            or _parse_utc_ts(job.updated_at)
                            or _parse_utc_ts(job.created_at)
                            or now
                        )
                        elapsed_delivering = max(0.0, now - ref_ts)
                        if (
                            elapsed_delivering >= CALLBACK_ORPHAN_DELIVERING_WATCHER_DEAD_GRACE_S
                            and cid
                            and cur_wd == "eligible"
                        ):
                            redelivered = False
                            with contextlib.suppress(Exception):
                                redelivered = bool(
                                    deliver_callback_to_session(
                                        cid,
                                        format_callback_prompt(job),
                                        job_id=job.job_id,
                                        cwd_hint=job.caller_cwd,
                                    )
                                )
                            if redelivered:
                                _converge_job_to_delivered_locked(
                                    job.job_id,
                                    exit_code=job.exit_code,
                                    allow_from_failed_reason="Safe redelivery succeeded during orphan reconcile",
                                )
                                summary["redelivered_type_b"].append(job.job_id)
                                continue

                        # Top-3 Root Cause 4: when original watcher died (e.g. across server/host
                        # restart) but the caller is STILL reachable / in a legitimate waiting state,
                        # adopt permanently under server ownership instead of reaping after 4 hours!
                        caller_is_reachable = (not caller_gone) or (
                            cur_wd in CALLBACK_LEGITIMATE_WAIT_DISPOSITIONS
                        )
                        if caller_is_reachable:
                            if (
                                getattr(job, "watcher_ownership", "watcher_owned") != "server_adopted"
                                or (getattr(job, "owner_boot_id", None) or "") != cur_server_boot_id
                            ):
                                adopt_orphan_dispatch_watcher(
                                    job.job_id,
                                    new_owner_boot_id=cur_server_boot_id,
                                    prior_job_status=cur_status,
                                    prior_delivery_state=cur_ds,
                                    reason="delivering_watcher_dead_caller_reachable_adopted",
                                )
                                summary["adopted_delivering"].append(job.job_id)
                            continue

                        if elapsed_delivering >= CALLBACK_ORPHAN_DELIVERING_WATCHER_DEAD_GRACE_S:
                            reap_orphan_dispatch_job(
                                job.job_id,
                                reap_reason="orphan_delivering_watcher_dead",
                                reap_trigger=trigger,
                                prior_job_status=cur_status,
                                prior_delivery_state=cur_ds,
                                prior_wait_disposition=cur_wd,
                                watcher_alive=False,
                                redelivery_attempted=True,
                                elapsed_since_update_s=elapsed_delivering,
                                grace_s=CALLBACK_ORPHAN_DELIVERING_WATCHER_DEAD_GRACE_S,
                            )
                            summary["reaped_type_b"].append(job.job_id)
        except ActionContractError as exc:
            logger.warning(
                "Orphan/ledger reconciliation skipped %s due to ontology contract error: %s",
                job_path.name,
                exc,
            )
        except Exception:
            logger.debug(
                "Orphan/ledger reconciliation failed for %s",
                job_path.name,
                exc_info=True,
            )

    # 2. 在 flock 下对账并安全修剪 .active-callback-callers.json
    lock_path = dispatch_store_dir() / _ACTIVE_CALLBACK_CALLERS_LOCK_FILENAME
    with _flock_path(lock_path):
        old_callers, seeded = _read_active_callback_callers_raw()
        rebuilt = _rebuild_active_callback_callers()
        if rebuilt != old_callers or not seeded:
            _write_active_callback_callers_raw(rebuilt, seeded=True)
        summary["active_callers_healed"] = len(rebuilt - initial_callers)
        summary["active_callers_pruned"] = len(initial_callers - rebuilt)

    return summary


register_hot_cache(
    "async_dispatch_jobs",
    _evict_stale_dispatch_buckets,
    dispatch_cache_stats,
)


class _RedactingLogStream:
    """把写进 watcher 日志的文本按高置信脱敏规则改写后再落盘（#183）。"""

    def __init__(self, stream: Any) -> None:
        self._stream = stream

    def write(self, data: Any) -> Any:
        text = data if isinstance(data, str) else str(data)
        try:
            from frago.security.redaction import redact_string

            text = redact_string(text)
        except Exception:  # noqa: BLE001
            pass
        return self._stream.write(text)

    def writelines(self, lines: Any) -> None:
        for line in lines:
            self.write(line)

    def flush(self) -> None:
        with contextlib.suppress(Exception):
            self._stream.flush()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._stream, name)


def _install_redacting_watcher_logs() -> None:
    """离线 watcher 子进程：stdout/stderr 一律先脱敏再进日志文件。"""
    for name in ("stdout", "stderr"):
        stream = getattr(sys, name, None)
        if stream is None or isinstance(stream, _RedactingLogStream):
            continue
        setattr(sys, name, _RedactingLogStream(stream))


def main(argv: list[str] | None = None) -> int:
    args = list(argv if argv is not None else sys.argv[1:])
    job_file: str | None = None
    i = 0
    while i < len(args):
        if args[i] == "--job-file" and i + 1 < len(args):
            job_file = args[i + 1]
            i += 2
        else:
            i += 1
    if not job_file:
        return 2
    _install_redacting_watcher_logs()
    # 父进程交来的真凭据条目只在本进程内存里还原，读完立刻从环境弹出，不再传给孙进程。
    handoff_blob = os.environ.pop(DISPATCH_ENV_HANDOFF_ENV, "").strip()
    if handoff_blob:
        with contextlib.suppress(ValueError, TypeError):
            handoff_entries = json.loads(handoff_blob)
            if isinstance(handoff_entries, list):
                register_dispatch_env_handoff(Path(job_file).stem, handoff_entries)
    job = execute_dispatch_job(Path(job_file))
    return 0 if job is not None else 1


if __name__ == "__main__":
    raise SystemExit(main())
