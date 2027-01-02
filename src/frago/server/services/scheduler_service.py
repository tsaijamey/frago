"""Scheduler service — frago 的定时执行底座。

定时任务持久化在 ~/.frago/schedules.json，按性质分三种形态：

  kind=command   一条 shell 命令      → frago 自己执行
  kind=recipe    一个配方             → frago 自己执行
  kind=prompt    一句自然语言任务      → 交给 CoreAgent（frago-core 自己的 agent 循环）

**三种都不经过 PA。** 2026-04 到 2026-08 之间命令和配方是经过的，代价是：agent
会话起不来时，任务只在日志里留一行警告然后无声地不发生。2026-09 起自然语言任务
也不再投给 PA，改由调度器拉起 CoreAgent 子进程，跑完交回一行结论——跟命令、配方
一样有执行记录、有成败。CoreAgent 用哪个连接，由设置页的「CoreAgent」角色决定。

PA 仍可以是 ``frago schedule add`` 的调用方（agent 可以给自己或给系统安排定时任务）。

执行完的通知回路见 schedule_executor 模块的模块文档。
"""

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import sys
import threading
import time
import uuid
from collections.abc import Callable, Coroutine
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Optional

from frago.file_guard import (
    FileLockTimeoutError,
    ProtectedFileReadError,
    atomic_write_text,
    backup_corrupted_file,
    has_nonempty_file,
    locked_file,
)

logger = logging.getLogger(__name__)

# How often the scheduler checks for due recipes (seconds)
TICK_INTERVAL = 5

#: 服务刚起来到第一跳之间的等待（秒）。测试拨到很小，好让循环一跳就跑起来。
INITIAL_DELAY_S = 5

#: 长跑会话的看护隔多久走一趟（秒）。比调度那一跳慢得多：它盯的是「三十分钟没有新记录」
#: 这种慢故障，而每一趟都要读会话清单、问 tmux。
WATCHDOG_EVERY_S = 300

# 执行记录里存多长的那句答复。整份记录跟着任务一起写在 schedules.json 里、最多留 50 条，
# 答复不设上限的话，一个爱长篇大论的任务能把那个文件撑到读写都变慢。再长的属于「去看那
# 场会话」——会话编号就在同一条记录上。
_ANSWER_LIMIT = 1200


def _now_utc() -> datetime:
    return datetime.now()


def _parse_dt(s: str | None) -> datetime | None:
    if not s:
        return None
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is not None:
        dt = dt.replace(tzinfo=None)
    return dt


def _parse_interval(spec: str) -> int:
    """Parse interval spec like '30s', '10m', '2h' into seconds."""
    spec = spec.strip().lower()
    if spec.endswith("s"):
        return int(spec[:-1])
    elif spec.endswith("m"):
        return int(spec[:-1]) * 60
    elif spec.endswith("h"):
        return int(spec[:-1]) * 3600
    else:
        return int(spec)


class SchedulerService:
    """定时任务的调度与执行。机械任务自己跑，自然语言任务转给 PA。"""

    _instance: Optional["SchedulerService"] = None
    _lock = threading.Lock()

    def __init__(self) -> None:
        self._task: asyncio.Task | None = None
        self._stop_event = asyncio.Event()
        self._schedules: list[dict[str, Any]] = []
        self._schedules_path = Path.home() / ".frago" / "schedules.json"
        self._loaded_stat: tuple[int, int, int] | None = None
        self._loaded_path: Path | None = None
        # PA enqueue function — set by app.py during startup
        self._pa_enqueue: Callable[[dict[str, Any]], Coroutine] | None = None
        # Track schedules with active (unresolved) tasks for overlap control
        self._active_schedule_ids: set = set()
        # Synchronous pre-semaphore slot claim registries: prevent tick re-spawning duplicates
        # while tasks wait behind _concurrency_sem during burst minutes (e.g. 08:17).
        self._pending_schedule_ids: set[str] = set()
        self._pending_slots: set[tuple[str, str]] = set()
        # Per-schedule_id reentrancy lock: prevents concurrent runs across tick & manual trigger
        self._schedule_locks: dict[str, asyncio.Lock] = {}
        # Concurrent execution tasks spawned by _loop so one long schedule never freezes others
        self._running_tasks: set[asyncio.Task[Any]] = set()
        self._concurrency_sem: asyncio.Semaphore | None = None
        self._max_concurrent_runs: int = 8

    def _get_schedule_lock(self, schedule_id: str) -> asyncio.Lock:
        lock = self._schedule_locks.get(schedule_id)
        if lock is None:
            lock = asyncio.Lock()
            self._schedule_locks[schedule_id] = lock
        return lock

    @classmethod
    def get_instance(cls) -> "SchedulerService":
        if cls._instance is None:
            with cls._lock:
                if cls._instance is None:
                    cls._instance = cls()
        return cls._instance

    _CONFIG_LOCK_TIMEOUT_S = 5.0
    _RUNTIME_LOCK_TIMEOUT_S = 1.0
    _AUDIT_MAX_BYTES = 2 * 1024 * 1024

    def _audit_path(self) -> Path:
        return self._schedules_path.with_name(f"{self._schedules_path.stem}.audit.jsonl")

    def _append_audit(
        self,
        *,
        action: str,
        schedule_id: str,
        schedule_name: str,
        before_count: int,
        after_count: int,
        after_sha256: str,
        changes: dict[str, dict[str, Any]] | None = None,
    ) -> None:
        audit_path = self._audit_path()
        record: dict[str, Any] = {
            "ts": _now_utc().isoformat(),
            "action": action,
            "schedule_id": schedule_id,
            "schedule_name": schedule_name,
            "pid": os.getpid(),
            "argv": list(sys.argv[:6]),
            "before_count": before_count,
            "after_count": after_count,
            "after_sha256": after_sha256,
        }
        if changes:
            record["changes"] = changes
        try:
            audit_path.parent.mkdir(parents=True, exist_ok=True)
            if audit_path.exists() and audit_path.stat().st_size >= self._AUDIT_MAX_BYTES:
                rotated = audit_path.with_name(f"{audit_path.name}.1")
                os.replace(audit_path, rotated)
            with audit_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
        except OSError as exc:
            logger.warning("[scheduler] Failed to append audit log: %s", exc)

    def _load(self, *, strict: bool = False, force: bool = False) -> None:
        if not self._schedules_path.exists():
            self._schedules = []
            self._loaded_stat = None
            self._loaded_path = self._schedules_path
            return
        try:
            st = self._schedules_path.stat()
            stat_key = (st.st_ino, st.st_mtime_ns, st.st_size)
            if (
                not force
                and not strict
                and self._loaded_path == self._schedules_path
                and self._loaded_stat == stat_key
            ):
                return
            raw_text = self._schedules_path.read_text(encoding="utf-8")
            if not raw_text.strip():
                self._schedules = []
                self._loaded_stat = stat_key
                self._loaded_path = self._schedules_path
                return
            data = json.loads(raw_text)
            if not isinstance(data, dict) or not isinstance(data.get("schedules", []), list):
                raise KeyError("schedules must be a list")
            self._schedules = [
                self._migrate_schedule(s) for s in data.get("schedules", [])
            ]
            self._loaded_stat = stat_key
            self._loaded_path = self._schedules_path
        except (json.JSONDecodeError, KeyError, TypeError, OSError) as e:
            logger.warning(f"Failed to load schedules: {e}")
            self._loaded_stat = None
            if strict and has_nonempty_file(self._schedules_path):
                backup_corrupted_file(self._schedules_path, reason="corrupt")
                raise ProtectedFileReadError(
                    f"Refusing to overwrite corrupted schedules file {self._schedules_path}: {e}"
                ) from e
            self._schedules = []

    def _save(self) -> str:
        payload = json.dumps({"schedules": self._schedules}, ensure_ascii=False, indent=2)
        atomic_write_text(self._schedules_path, payload, encoding="utf-8", save_lkg=True)
        try:
            st = self._schedules_path.stat()
            self._loaded_stat = (st.st_ino, st.st_mtime_ns, st.st_size)
            self._loaded_path = self._schedules_path
        except OSError:
            self._loaded_stat = None
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]

    # --- PA integration ---

    def set_pa_enqueue(self, enqueue_fn: Callable[[dict[str, Any]], Coroutine]) -> None:
        """Register the PA message queue enqueue function.

        Called by app.py during startup (bidirectional wiring).
        """
        self._pa_enqueue = enqueue_fn

    def update_schedule_result(
        self, schedule_id: str, status: str, task_id: str | None = None
    ) -> None:
        """Update schedule execution result. Called by PA after decision."""
        try:
            with locked_file(self._schedules_path, timeout_s=self._RUNTIME_LOCK_TIMEOUT_S, exclusive=True):
                self._load(strict=True)
                for s in self._schedules:
                    if s["id"] == schedule_id:
                        s["last_status"] = status
                        # Append to history
                        history = s.setdefault("history", [])
                        entry: dict[str, Any] = {
                            "triggered_at": s.get("last_run_at", _now_utc().isoformat()),
                            "status": status,
                            "msg_id": "",
                            "task_id": task_id,
                        }
                        history.append(entry)
                        # Keep only the most recent 50 entries
                        if len(history) > 50:
                            s["history"] = history[-50:]
                        self._save()
                        # Clear active flag for overlap control
                        self._active_schedule_ids.discard(schedule_id)
                        logger.info(
                            "[scheduler] Schedule %s result updated: %s (task=%s)",
                            schedule_id, status, task_id,
                        )
                        return
                logger.warning("[scheduler] update_schedule_result: schedule %s not found", schedule_id)
        except (FileLockTimeoutError, ProtectedFileReadError) as exc:
            logger.warning("[scheduler] update_schedule_result skipped (%s): %s", schedule_id, exc)

    @staticmethod
    def _migrate_schedule(s: dict[str, Any]) -> dict[str, Any]:
        """Migrate old schedule format to new format (backward compat)."""
        if "name" not in s:
            s["name"] = s.get("recipe_name", "unnamed")
        if "prompt" not in s:
            recipe = s.get("recipe_name", "")
            s["prompt"] = f"执行 recipe {recipe}" if recipe else ""
        if "recipe" not in s and "recipe_name" in s:
            s["recipe"] = s.get("recipe_name")
        if "cron" not in s:
            s["cron"] = None
        if "overlap" not in s:
            s["overlap"] = "skip"
        if "timeout" not in s:
            s["timeout"] = 7200
        if "history" not in s:
            s["history"] = []
        if "reply_channel" not in s:
            s["reply_channel"] = None
        if "reply_context" not in s:
            s["reply_context"] = {}
        # kind 是后加的。老记录按「有 employee_id 是员工型，有 recipe 是配方型，否则是自然语言型」推断，
        # 推断结果落盘，之后不再重算——否则改了字段会让形态跟着漂。
        if "kind" not in s:
            if s.get("employee_id"):
                s["kind"] = "employee"
            elif s.get("recipe") or s.get("recipe_name"):
                s["kind"] = "recipe"
            else:
                s["kind"] = "prompt"
        if "employee_id" not in s:
            s["employee_id"] = None
        if "session_title_template" not in s:
            s["session_title_template"] = None
        if "command" not in s:
            s["command"] = None
        if "cwd" not in s:
            s["cwd"] = None
        # 自然语言任务交给 CoreAgent 时带的：用哪份说明书、允许与禁止哪些工具调用。
        # 两张名单的写法照搬 Claude Code 的权限规则，如 Read、Bash(git log:*)。
        if "instructions" not in s:
            s["instructions"] = None
        for key in ("allowed_tools", "disallowed_tools"):
            if key not in s:
                s[key] = []
        if "notify" not in s:
            # 老任务一律不通知：它们此前从没推送过，升级不该让人突然被刷屏。
            s["notify"] = {"on": "never", "to": None, "context": {}}
        for k, v in (
            ("last_success_at", None), ("last_digest", None),
            ("consecutive_failures", 0), ("staleness_notified_at", None),
        ):
            if k not in s:
                s[k] = v
        return s

    # --- CRUD ---

    def add_schedule(
        self,
        recipe_name: str | None = None,
        interval_seconds: int | None = None,
        params: dict[str, Any] | None = None,
        start_at: str | None = None,
        end_at: str | None = None,
        name: str | None = None,
        prompt: str | None = None,
        cron: str | None = None,
        overlap: str = "skip",
        timeout: int = 7200,
        reply_channel: str | None = None,
        reply_context: dict[str, Any] | None = None,
        command: str | None = None,
        cwd: str | None = None,
        notify: dict[str, Any] | None = None,
        instructions: str | None = None,
        allowed_tools: list[str] | None = None,
        disallowed_tools: list[str] | None = None,
        employee_id: str | None = None,
        session_title_template: str | None = None,
        kind: str | None = None,
    ) -> dict[str, Any]:
        with locked_file(self._schedules_path, timeout_s=self._CONFIG_LOCK_TIMEOUT_S, exclusive=True):
            self._load(strict=True)
            before_count = len(self._schedules)
            clean_emp = str(employee_id).strip().lstrip("@") if employee_id else None
            clean_tpl = str(session_title_template).strip() if session_title_template else None
            explicit_kind = str(kind or "").strip().lower() or None
            if explicit_kind in ("employee", "recipe", "command", "prompt"):
                resolved_kind = explicit_kind
            elif clean_emp:
                resolved_kind = "employee"
            elif command:
                resolved_kind = "command"
            elif recipe_name:
                resolved_kind = "recipe"
            else:
                resolved_kind = "prompt"
            schedule_name = (
                name
                or recipe_name
                or (f"@{clean_emp}" if clean_emp else "")
                or (command or "")[:40]
                or "unnamed"
            )
            schedule_prompt = prompt or (f"执行 recipe {recipe_name}" if recipe_name else "")
            schedule = {
                "id": f"sch_{uuid.uuid4().hex[:8]}",
                "name": schedule_name,
                "kind": resolved_kind,
                "employee_id": clean_emp,
                "session_title_template": clean_tpl,
                "prompt": schedule_prompt,
                "recipe": recipe_name,
                "recipe_name": recipe_name,  # backward compat
                "command": command,
                "cwd": cwd,
                "instructions": instructions,
                "allowed_tools": list(allowed_tools or []),
                "disallowed_tools": list(disallowed_tools or []),
                "notify": notify or {"on": "change", "to": None, "context": {}},
                "params": params or {},
                "interval_seconds": interval_seconds,
                "cron": cron,
                "overlap": overlap,
                "timeout": timeout,
                "start_at": start_at,
                "end_at": end_at,
                "reply_channel": reply_channel,
                "reply_context": reply_context or {},
                "enabled": True,
                "created_at": _now_utc().isoformat(),
                "last_run_at": None,
                "last_status": None,
                "last_success_at": None,
                "last_digest": None,
                "consecutive_failures": 0,
                "staleness_notified_at": None,
                "run_count": 0,
                "history": [],
            }
            self._schedules.append(schedule)
            sha = self._save()
            self._append_audit(
                action="add",
                schedule_id=schedule["id"],
                schedule_name=schedule_name,
                before_count=before_count,
                after_count=len(self._schedules),
                after_sha256=sha,
            )
            logger.info("[scheduler] Added schedule %s (%s, kind=%s)", schedule["id"], schedule_name, resolved_kind)
            return schedule

    def update_schedule(self, schedule_id: str, **updates: Any) -> dict[str, Any] | None:
        """原地更新一条定时任务的可编辑字段，保留 ID、创建时间、历史与运行统计。"""
        with locked_file(self._schedules_path, timeout_s=self._CONFIG_LOCK_TIMEOUT_S, exclusive=True):
            self._load(strict=True)
            before_count = len(self._schedules)
            target: dict[str, Any] | None = None
            for s in self._schedules:
                if s["id"] == schedule_id:
                    target = s
                    break
            if target is None:
                return None

            editable_keys = (
                "name",
                "kind",
                "employee_id",
                "session_title_template",
                "prompt",
                "recipe",
                "recipe_name",
                "command",
                "cwd",
                "params",
                "instructions",
                "allowed_tools",
                "disallowed_tools",
                "interval_seconds",
                "cron",
                "overlap",
                "timeout",
                "start_at",
                "end_at",
                "notify",
                "enabled",
            )
            changes: dict[str, dict[str, Any]] = {}
            for key in editable_keys:
                if key not in updates:
                    continue
                old_val = target.get(key)
                val = updates[key]
                if key in ("employee_id", "session_title_template"):
                    val = str(val).strip() if val else None
                elif key in ("allowed_tools", "disallowed_tools"):
                    val = list(val or [])
                elif key == "params":
                    val = dict(val or {})
                if old_val != val:
                    changes[key] = {"before": old_val, "after": val}
                target[key] = val

            if "recipe" in updates and "recipe_name" not in updates:
                target["recipe_name"] = target.get("recipe")
            elif "recipe_name" in updates and "recipe" not in updates:
                target["recipe"] = target.get("recipe_name")

            sha = self._save()
            self._append_audit(
                action="update",
                schedule_id=schedule_id,
                schedule_name=str(target.get("name") or schedule_id),
                before_count=before_count,
                after_count=len(self._schedules),
                after_sha256=sha,
                changes=changes,
            )
            logger.info("[scheduler] Updated schedule %s (fields=%s)", schedule_id, sorted(changes.keys()))
            return target

    def bind_schedule_employee(
        self,
        schedule_id: str,
        employee_id: str | None,
    ) -> dict[str, Any] | None:
        """原地绑定或解绑定时任务的归属员工（保留原有执行形态 `kind`，严守本体 `ScheduleRuleSpec` 约束）。"""
        from frago.employee.store import get_post
        from frago.ontology.runtime import SCHEDULE_EMPLOYEE_ATTRIBUTION_KINDS

        clean_emp = str(employee_id or "").strip().lstrip("@") or None
        if clean_emp is not None and get_post(clean_emp) is None:
            raise ValueError(f"数字员工 @{clean_emp} 不存在或已被删除")

        with locked_file(self._schedules_path, timeout_s=self._CONFIG_LOCK_TIMEOUT_S, exclusive=True):
            self._load(strict=True)
            before_count = len(self._schedules)
            target: dict[str, Any] | None = None
            for s in self._schedules:
                if s["id"] == schedule_id:
                    target = s
                    break
            if target is None:
                return None

            current_kind = str(
                target.get("kind")
                or (
                    "employee"
                    if target.get("employee_id")
                    else ("recipe" if (target.get("recipe") or target.get("recipe_name")) else "prompt")
                )
            ).strip().lower()
            if current_kind not in SCHEDULE_EMPLOYEE_ATTRIBUTION_KINDS:
                raise ValueError(
                    f"定时任务 {schedule_id} 的形态为 '{current_kind}'，仅 {list(SCHEDULE_EMPLOYEE_ATTRIBUTION_KINDS)} 形态支持绑定归属员工"
                )
            if current_kind == "employee" and clean_emp is None:
                raise ValueError("employee 形态的定时任务必须绑定一名数字员工，不能解绑为空")

            old_emp = target.get("employee_id")
            if old_emp != clean_emp:
                target["employee_id"] = clean_emp
                sha = self._save()
                self._append_audit(
                    action="bind_employee",
                    schedule_id=schedule_id,
                    schedule_name=str(target.get("name") or schedule_id),
                    before_count=before_count,
                    after_count=len(self._schedules),
                    after_sha256=sha,
                    changes={"employee_id": {"before": old_emp, "after": clean_emp}},
                )
                logger.info(
                    "[scheduler] Bound schedule %s (kind=%s) employee_id: %s -> %s",
                    schedule_id,
                    current_kind,
                    old_emp,
                    clean_emp,
                )
            return target

    def preview_next_runs(
        self,
        schedule_like: dict[str, Any],
        *,
        count: int = 3,
        employee_title: str | None = None,
    ) -> list[dict[str, Any]]:
        """计算未来 N 次触发时间及对应的动态会话标题预览。"""
        from frago.server.services import schedule_executor as ex

        n = max(1, min(int(count), 10))
        now = _now_utc()
        cron_expr = str(schedule_like.get("cron") or "").strip()
        interval = schedule_like.get("interval_seconds")
        times: list[datetime] = []

        if cron_expr:
            try:
                from croniter import croniter

                it = croniter(cron_expr, now)
                for _ in range(n):
                    times.append(it.get_next(datetime))
            except (ValueError, KeyError):
                times = []
        elif interval and int(interval) > 0:
            sec = int(interval)
            for i in range(n):
                times.append(now + timedelta(seconds=sec * (i + 1)))

        if not times:
            times = [now + timedelta(days=i + 1) for i in range(n)]

        base_seq = max(
            int(schedule_like.get("run_count") or 0),
            len(schedule_like.get("history") or []),
        )
        rows: list[dict[str, Any]] = []
        for idx, dt in enumerate(times):
            seq = base_seq + idx + 1
            rows.append(
                {
                    "seq": seq,
                    "triggered_at": dt.isoformat(),
                    "session_title": ex.render_session_title(
                        schedule_like,
                        triggered_at=dt,
                        seq=seq,
                        employee_title=employee_title,
                    ),
                }
            )
        return rows

    def remove_schedule(self, schedule_id: str) -> bool:
        with locked_file(self._schedules_path, timeout_s=self._CONFIG_LOCK_TIMEOUT_S, exclusive=True):
            self._load(strict=True)
            before_count = len(self._schedules)
            removed = next((s for s in self._schedules if s["id"] == schedule_id), None)
            if removed is None:
                return False
            self._schedules = [s for s in self._schedules if s["id"] != schedule_id]
            sha = self._save()
            removed_name = str(removed.get("name") or schedule_id)
            self._append_audit(
                action="remove",
                schedule_id=schedule_id,
                schedule_name=removed_name,
                before_count=before_count,
                after_count=len(self._schedules),
                after_sha256=sha,
            )
            logger.info("[scheduler] Removed schedule %s (%s)", schedule_id, removed_name)
            return True

    def toggle_schedule(self, schedule_id: str) -> bool | None:
        with locked_file(self._schedules_path, timeout_s=self._CONFIG_LOCK_TIMEOUT_S, exclusive=True):
            self._load(strict=True)
            before_count = len(self._schedules)
            for s in self._schedules:
                if s["id"] == schedule_id:
                    old_enabled = bool(s.get("enabled", True))
                    s["enabled"] = not old_enabled
                    sha = self._save()
                    self._append_audit(
                        action="toggle",
                        schedule_id=schedule_id,
                        schedule_name=str(s.get("name") or schedule_id),
                        before_count=before_count,
                        after_count=len(self._schedules),
                        after_sha256=sha,
                        changes={"enabled": {"before": old_enabled, "after": s["enabled"]}},
                    )
                    logger.info("[scheduler] Toggled schedule %s enabled=%s", schedule_id, s["enabled"])
                    return s["enabled"]
            return None

    def list_schedules(self) -> list[dict[str, Any]]:
        self._load()
        return self._schedules

    # --- Service lifecycle ---

    async def start(self) -> None:
        await asyncio.to_thread(self._load)
        if self._task is not None and not self._task.done():
            logger.warning("Recipe scheduler already running")
            return
        self._stop_event.clear()
        self._task = asyncio.create_task(self._loop())
        count = len(self._schedules)
        logger.info(f"Recipe scheduler started ({count} schedule{'s' if count != 1 else ''})")

    async def stop(self) -> None:
        if self._task is not None and not self._task.done():
            self._stop_event.set()
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None
        if self._running_tasks:
            tasks = list(self._running_tasks)
            for t in tasks:
                if not t.done():
                    t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            self._running_tasks.clear()
        logger.info("Recipe scheduler stopped")

    def is_running(self) -> bool:
        return self._task is not None and not self._task.done()

    def _spawn_due_execution(
        self,
        schedule: dict[str, Any],
        *,
        slot_due_at: datetime | None = None,
    ) -> asyncio.Task[Any] | None:
        """将到期任务隔离到独立 asyncio.Task 并发执行，并在信号量排队前同步抢占当前时间槽。"""
        schedule_id = schedule["id"]
        overlap = schedule.get("overlap", "skip")
        slot_key = (schedule_id, slot_due_at.isoformat()) if slot_due_at is not None else None

        if overlap == "skip" and (
            schedule_id in self._active_schedule_ids
            or schedule_id in self._pending_schedule_ids
        ):
            return None
        if slot_key is not None and slot_key in self._pending_slots:
            return None

        self._pending_schedule_ids.add(schedule_id)
        if slot_key is not None:
            self._pending_slots.add(slot_key)

        if self._concurrency_sem is None:
            self._concurrency_sem = asyncio.Semaphore(max(1, int(self._max_concurrent_runs)))
        sem = self._concurrency_sem

        async def _guarded_run() -> None:
            try:
                async with sem:
                    await self._execute(schedule, slot_due_at=slot_due_at)
            finally:
                self._pending_schedule_ids.discard(schedule_id)
                if slot_key is not None:
                    self._pending_slots.discard(slot_key)

        task = asyncio.create_task(_guarded_run())
        self._running_tasks.add(task)
        task.add_done_callback(self._running_tasks.discard)
        return task

    def _current_due_slot(self, schedule: dict[str, Any], now: datetime) -> datetime | None:
        """Return the due slot timestamp when ``schedule`` is due at ``now``, else ``None``."""
        interval = schedule.get("interval_seconds")
        cron_expr = schedule.get("cron")
        last_run = _parse_dt(schedule.get("last_run_at"))

        if cron_expr:
            try:
                from croniter import croniter
                base = last_run or _parse_dt(schedule.get("created_at")) or now
                cron = croniter(cron_expr, base)
                next_run = cron.get_next(datetime)
                return next_run if now >= next_run else None
            except (ValueError, KeyError) as e:
                logger.warning("[scheduler] Invalid cron expression for %s: %s", schedule["id"], e)
                return None
        elif interval:
            due_at = last_run + timedelta(seconds=interval) if last_run else now
            return due_at if now >= due_at else None
        return None

    def _is_due(self, schedule: dict[str, Any], now: datetime) -> bool:
        """Check if a schedule is due for triggering."""
        return self._current_due_slot(schedule, now) is not None

    def _next_run_at(self, schedule: dict[str, Any]) -> datetime | None:
        """Calculate the next run time for a schedule."""
        interval = schedule.get("interval_seconds")
        cron_expr = schedule.get("cron")
        last_run = _parse_dt(schedule.get("last_run_at"))
        now = _now_utc()

        if cron_expr:
            try:
                from croniter import croniter
                base = last_run or _parse_dt(schedule.get("created_at")) or now
                cron = croniter(cron_expr, base)
                return cron.get_next(datetime)
            except (ValueError, KeyError):
                return None
        elif interval:
            if last_run:
                return last_run + timedelta(seconds=interval)
            return now
        return None

    def _period_seconds(self, schedule: dict[str, Any]) -> int | None:
        """这条任务多久跑一次。cron 型取相邻两次触发的间隔。"""
        interval = schedule.get("interval_seconds")
        if interval:
            return int(interval)
        cron_expr = schedule.get("cron")
        if not cron_expr:
            return None
        try:
            from croniter import croniter

            base = _now_utc()
            it = croniter(cron_expr, base)
            first = it.get_next(datetime)
            second = it.get_next(datetime)
            return int((second - first).total_seconds())
        except (ValueError, KeyError):
            return None

    def _mark_staleness_notified_sync(self, schedule_id: str, now_iso: str) -> None:
        try:
            with locked_file(
                self._schedules_path, timeout_s=self._RUNTIME_LOCK_TIMEOUT_S, exclusive=True
            ):
                self._load(strict=True)
                for s in self._schedules:
                    if s["id"] == schedule_id:
                        s["staleness_notified_at"] = now_iso
                        self._save()
                        break
        except (FileLockTimeoutError, ProtectedFileReadError) as exc:
            logger.warning("[scheduler] staleness writeback skipped (%s): %s", schedule_id, exc)

    def _disable_expired_schedule_sync(self, schedule_id: str) -> None:
        try:
            with locked_file(
                self._schedules_path, timeout_s=self._RUNTIME_LOCK_TIMEOUT_S, exclusive=True
            ):
                self._load(strict=True)
                for s in self._schedules:
                    if s["id"] == schedule_id:
                        s["enabled"] = False
                        self._save()
                        break
            logger.info("[scheduler] Schedule %s expired (end_at reached), disabled", schedule_id)
        except (FileLockTimeoutError, ProtectedFileReadError) as exc:
            logger.warning("[scheduler] expire writeback skipped (%s): %s", schedule_id, exc)

    def _record_run_start_sync(
        self,
        schedule_id: str,
        now_iso: str,
        fallback: dict[str, Any],
        *,
        slot_due_at: datetime | None = None,
    ) -> dict[str, Any] | None:
        """Atomically verify slot (when ``slot_due_at`` is set) and record run start.

        Returns ``None`` only when ``slot_due_at`` was supplied and disk state already
        shows ``last_run_at >= slot_due_at`` (i.e. this slot was already claimed).
        """
        try:
            with locked_file(
                self._schedules_path, timeout_s=self._RUNTIME_LOCK_TIMEOUT_S, exclusive=True
            ):
                self._load(strict=True)
                for s in self._schedules:
                    if s["id"] == schedule_id:
                        if slot_due_at is not None:
                            disk_last = _parse_dt(s.get("last_run_at"))
                            if disk_last is not None and disk_last >= slot_due_at:
                                return None
                        s["last_run_at"] = now_iso
                        s["run_count"] = s.get("run_count", 0) + 1
                        self._save()
                        return s
        except (FileLockTimeoutError, ProtectedFileReadError) as exc:
            logger.warning("[scheduler] last_run_at writeback skipped (%s): %s", schedule_id, exc)
            if slot_due_at is not None:
                mem_last = _parse_dt(fallback.get("last_run_at"))
                if mem_last is not None and mem_last >= slot_due_at:
                    return None
            fallback["last_run_at"] = now_iso
            fallback["run_count"] = fallback.get("run_count", 0) + 1
        return fallback

    def _write_native_result_sync(
        self,
        schedule_id: str,
        schedule: dict[str, Any],
        outcome: Any,
        decision: Any,
        notify_result: dict[str, Any],
        triggered_at: str | None,
    ) -> None:
        try:
            with locked_file(
                self._schedules_path, timeout_s=self._RUNTIME_LOCK_TIMEOUT_S, exclusive=True
            ):
                self._load(strict=True)
                for s in self._schedules:
                    if s["id"] != schedule_id:
                        continue
                    if triggered_at is None and schedule.get("last_run_at"):
                        s["last_run_at"] = schedule["last_run_at"]
                        s["run_count"] = max(
                            int(s.get("run_count", 0)), int(schedule.get("run_count", 0))
                        )
                    s["last_status"] = "success" if outcome.ok else "failed"
                    s["last_session_id"] = outcome.session_id or None
                    if outcome.session_title:
                        s["last_session_title"] = outcome.session_title
                    if outcome.ok:
                        s["last_success_at"] = _now_utc().isoformat()
                        s["last_digest"] = outcome.digest
                        s["consecutive_failures"] = 0
                        s["staleness_notified_at"] = None
                    else:
                        s["consecutive_failures"] = int(s.get("consecutive_failures", 0)) + 1
                    notify_status = notify_result.get("status")
                    notify_error_text = (
                        str(notify_result.get("error") or notify_result.get("reason") or "")[:300]
                        if notify_status == "error"
                        else None
                    )
                    if notify_status == "error":
                        s["consecutive_notify_failures"] = (
                            int(s.get("consecutive_notify_failures") or 0) + 1
                        )
                        s["last_notify_error"] = notify_error_text
                        s["last_notify_error_at"] = _now_utc().isoformat()
                    elif notify_status == "ok":
                        s["consecutive_notify_failures"] = 0
                        s["last_notify_error"] = None
                    run_item = {
                        "triggered_at": triggered_at or s.get("last_run_at", _now_utc().isoformat()),
                        "manual": triggered_at is not None,
                        "status": s["last_status"],
                        "kind": s.get("kind"),
                        "exit_code": outcome.exit_code,
                        "duration_ms": outcome.duration_ms,
                        "error": outcome.error[:300] if outcome.error else "",
                        "notified": decision.should,
                        "notify_status": notify_status,
                        "notify_reason": decision.reason,
                        "notify_error": notify_error_text,
                        "task_id": None,
                        # 自然语言任务这一趟 CoreAgent 开的那场会话，以及命令/员工调用可能关联的会话编号。
                        "session_id": outcome.session_id or None,
                        "session_title": outcome.session_title or None,
                        "answer": outcome.stdout[:_ANSWER_LIMIT]
                        if outcome.kind in ("prompt", "employee")
                        else None,
                    }
                    s["last_run"] = run_item
                    history = s.setdefault("history", [])
                    history.append(run_item)
                    if len(history) > 50:
                        s["history"] = history[-50:]
                    self._save()
                    break
        except (FileLockTimeoutError, ProtectedFileReadError) as exc:
            logger.warning("[scheduler] native result writeback skipped (%s): %s", schedule_id, exc)

    async def _check_staleness(self) -> None:
        """该跑而没跑，本身就是要通报的事。

        定时任务最难发现的故障不是报错——报错至少有一行日志——而是它压根没触发：
        服务停过、机器睡过、任务被禁用了没人记得。这种情况下人以为它在跑，
        数据却停在几天前。所以这里主动喊一声，而且这条通知能发出去本身就证明
        调度器是活的，缩小了排查范围。
        """
        from frago.server.services import schedule_executor as ex

        now = _now_utc()
        for schedule in list(self._schedules):
            if not schedule.get("enabled", True):
                continue
            if (schedule.get("notify") or {}).get("on") in (None, "never"):
                continue
            if schedule.get("staleness_notified_at"):
                continue
            overdue = ex.is_stale(schedule, now, self._period_seconds(schedule))
            if overdue is None:
                continue
            text = ex.staleness_text(schedule, overdue, now=now)
            result = await asyncio.to_thread(ex.deliver, schedule, text, self._pa_enqueue)
            if result.get("status") == "queued":
                result = await self._enqueue_notice(schedule, text)
            await asyncio.to_thread(
                self._mark_staleness_notified_sync, schedule["id"], now.isoformat()
            )
            logger.warning(
                "[scheduler] %s 已逾期 %s 未成功运行，已通知（%s）",
                schedule["id"], overdue, result.get("status"),
            )

    async def _loop(self) -> None:
        await asyncio.sleep(INITIAL_DELAY_S)  # 服务刚起来那一下先让别的初始化跑完
        last_staleness_check: float | None = None
        last_watchdog_check: float | None = None
        while not self._stop_event.is_set():
            # Reload schedules each tick (stat-cached; skips parse when unchanged)
            await asyncio.to_thread(self._load)
            now = _now_utc()

            # 逾期巡检半小时一次就够——它盯的是「几个周期都没跑」这种慢故障
            mono = time.monotonic()
            if last_staleness_check is None or mono - last_staleness_check > 1800:
                last_staleness_check = mono
                try:
                    await self._check_staleness()
                except Exception as exc:  # noqa: BLE001
                    logger.warning("[scheduler] staleness check failed: %s", exc, exc_info=True)

            # 长跑会话的看护：没人看页面时也按节拍投一次旁路观察，静默太久推一条通知。
            # 判据那条路要读会话文件、问 tmux，丢进工作线程，别把调度循环卡住。
            mono = time.monotonic()
            if last_watchdog_check is None or mono - last_watchdog_check > WATCHDOG_EVERY_S:
                last_watchdog_check = mono
                try:
                    from frago.server.services.session_watchdog import get_watchdog

                    await asyncio.to_thread(get_watchdog().sweep)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("[scheduler] session watchdog sweep failed: %s", exc, exc_info=True)
            for schedule_id in [s["id"] for s in self._schedules]:
                schedule = next(
                    (s for s in self._schedules if s["id"] == schedule_id), None
                )
                if schedule is None or not schedule.get("enabled", True):
                    continue
                start = _parse_dt(schedule.get("start_at"))
                end = _parse_dt(schedule.get("end_at"))
                if start and now < start:
                    continue
                if end and now > end:
                    # Auto-disable expired schedules
                    await asyncio.to_thread(self._disable_expired_schedule_sync, schedule["id"])
                    continue
                due_slot = self._current_due_slot(schedule, now)
                if due_slot is not None:
                    # 避免同一轮重复派发已在运行中或信号量排队中的任务
                    if schedule.get("overlap", "skip") == "skip" and (
                        schedule["id"] in self._active_schedule_ids
                        or schedule["id"] in self._pending_schedule_ids
                    ):
                        continue
                    self._spawn_due_execution(schedule, slot_due_at=due_slot)
            # 唤醒已排队且资源水位允许的 P4 定时任务（同 schedule_id 自动去重覆盖）
            with contextlib.suppress(Exception):
                await self.drain_queued_schedules()
            # Wait for tick or stop
            try:
                await asyncio.wait_for(
                    self._stop_event.wait(), timeout=TICK_INTERVAL
                )
                break
            except TimeoutError:
                continue

    def _check_schedule_resource_admission(
        self,
        schedule: dict[str, Any],
        *,
        bypass_admission: bool = False,
    ) -> tuple[bool, dict[str, Any]]:
        """P4 无人值守定时任务资源边界准入检查（系统自保轻配方白名单走 P0 豁免）。"""
        if bypass_admission or os.environ.get("FRAGO_RESOURCE_ADMISSION_ENABLED", "1").strip() == "0":
            return True, {"decision": "admit", "priority": "P0", "reason": "bypassed"}
        from frago.resource_boundary.admission import (
            classify_admission_priority,
            count_active_background_runs,
            evaluate_dispatch_admission,
            is_system_self_protect_schedule,
            resolve_current_pressure_context,
        )

        is_whitelist = is_system_self_protect_schedule(schedule)
        priority = classify_admission_priority(
            origin="schedule",
            unattended_schedule=True,
            is_self_protect_whitelist=is_whitelist,
        )
        if priority == "P0":
            return True, {"decision": "admit", "priority": "P0", "reason": "self_protect_whitelist"}

        pressure_ctx = resolve_current_pressure_context()
        active_bg = count_active_background_runs(
            extra_active_schedules=max(0, len(self._active_schedule_ids) - 1)
        )
        decision = evaluate_dispatch_admission(
            priority=priority,
            pressure_ctx=pressure_ctx,
            active_background_count=active_bg,
            reuses_idle_resident=False,
            job_id=f"schedule:{schedule.get('id', 'unknown')}",
        )
        return decision.decision == "admit", {
            "decision": decision.decision,
            "priority": decision.priority,
            "pressure_state": decision.pressure_state,
            "reason": decision.reason,
            "self_memory_ratio": decision.self_memory_ratio,
        }

    def _enqueue_schedule_admission_sync(
        self,
        schedule: dict[str, Any],
        adm_meta: dict[str, Any],
    ) -> dict[str, Any]:
        """将受控 P4 定时任务写入本体持久化等待队列（同 schedule_id 自动去重覆盖）。"""
        from frago.session.store import get_default_session_store

        sid = str(schedule["id"])
        res = get_default_session_store().enqueue_resource_admission_item(
            queue_id=f"schq-{sid}",
            dedup_key=f"schedule:{sid}",
            item_kind="schedule",
            priority="P4",
            payload={"schedule_id": sid, "schedule_name": str(schedule.get("name") or sid)},
            enqueued_memory_ratio=float(adm_meta.get("self_memory_ratio") or 0.0),
            queue_reason=str(adm_meta.get("reason") or "resource_boundary_queue"),
        )
        logger.info(
            "[scheduler] Schedule %s (%s) queued by resource boundary "
            "(pressure=%s, reason=%s, dedup_replaced=%s)",
            sid,
            schedule.get("name") or sid,
            adm_meta.get("pressure_state"),
            adm_meta.get("reason"),
            res.get("dedup_replaced"),
        )
        return res

    async def drain_queued_schedules(self, *, pressure_ctx: Any | None = None) -> list[str]:
        """水位回落后唤醒本体队列中的 P4 定时任务（严格让位于更高优先级 P2/P3 队列）。"""
        from frago.resource_boundary.admission import (
            can_dequeue_schedule_item,
            count_active_background_runs,
            resolve_current_pressure_context,
        )
        from frago.session.async_dispatch import list_queued_dispatch_jobs
        from frago.session.store import get_default_session_store

        store = get_default_session_store()
        items = await asyncio.to_thread(
            store.list_resource_admission_queue,
            status="queued",
            item_kind="schedule",
        )
        if not items:
            return []

        ctx = pressure_ctx if pressure_ctx is not None else await asyncio.to_thread(resolve_current_pressure_context)
        higher_prio_queued = any(
            str(getattr(j, "admission_priority", None) or "P2") in ("P2", "P3")
            for j in await asyncio.to_thread(list_queued_dispatch_jobs)
        )
        active_bg = await asyncio.to_thread(
            count_active_background_runs,
            extra_active_schedules=len(self._active_schedule_ids),
        )
        launched: list[str] = []
        for item in items:
            if not can_dequeue_schedule_item(
                pressure_ctx=ctx,
                active_background_count=active_bg,
                has_higher_priority_queued_dispatches=higher_prio_queued,
            ):
                break
            sid = str((item.get("payload") or {}).get("schedule_id") or "").strip()
            removed = await asyncio.to_thread(store.remove_resource_admission_item, item["queue_id"])
            if not removed or not sid:
                continue
            schedule = next((s for s in self._schedules if s.get("id") == sid and s.get("enabled", True)), None)
            if schedule is None:
                continue
            if schedule.get("overlap", "skip") == "skip" and (
                sid in self._active_schedule_ids or sid in self._pending_schedule_ids
            ):
                continue
            self._spawn_dequeued_execution(schedule)
            launched.append(sid)
            active_bg += 1
        return launched

    def _spawn_dequeued_execution(self, schedule: dict[str, Any]) -> asyncio.Task[Any]:
        schedule_id = schedule["id"]
        self._pending_schedule_ids.add(schedule_id)
        if self._concurrency_sem is None:
            self._concurrency_sem = asyncio.Semaphore(max(1, int(self._max_concurrent_runs)))
        sem = self._concurrency_sem

        async def _guarded_run() -> None:
            try:
                async with sem:
                    await self._execute(schedule, _bypass_admission=True)
            finally:
                self._pending_schedule_ids.discard(schedule_id)

        task = asyncio.create_task(_guarded_run())
        self._running_tasks.add(task)
        task.add_done_callback(self._running_tasks.discard)
        return task

    async def _execute(
        self,
        schedule: dict[str, Any],
        *,
        _bypass_admission: bool = False,
        slot_due_at: datetime | None = None,
    ) -> None:
        """到期执行。按 schedule_id 加锁防并发重入并在锁内复验时间槽，受资源边界 P4 准入保护。"""
        schedule_id = schedule["id"]
        lock = self._get_schedule_lock(schedule_id)

        # Overlap check: skip if previous trigger is still active
        overlap = schedule.get("overlap", "skip")
        if overlap == "skip" and (schedule_id in self._active_schedule_ids or lock.locked()):
            logger.info(
                "[scheduler] Schedule %s: skipping due to active task (overlap=skip)",
                schedule_id,
            )
            return

        # Re-check slot before admission gate in case another task already claimed this slot
        if not _bypass_admission and slot_due_at is not None:
            current_mem = next(
                (s for s in self._schedules if s["id"] == schedule_id), schedule
            )
            mem_last = _parse_dt(current_mem.get("last_run_at"))
            if mem_last is not None and mem_last >= slot_due_at:
                logger.info(
                    "[scheduler] Schedule %s: slot %s already claimed (last_run_at=%s), skipping",
                    schedule_id,
                    slot_due_at.isoformat(),
                    current_mem.get("last_run_at"),
                )
                return

        # P4 resource boundary admission gate (deduped in persistent queue; timeout starts on actual run)
        admitted, adm_meta = await asyncio.to_thread(
            self._check_schedule_resource_admission,
            schedule,
            bypass_admission=_bypass_admission,
        )
        if not admitted:
            # Advance last_run_at so next 5s tick doesn't tight-loop re-enqueue the same slot,
            # and deduplicate in queue if a later cycle fires while still queued.
            now_iso = _now_utc().isoformat()
            claimed = await asyncio.to_thread(
                self._record_run_start_sync,
                schedule_id,
                now_iso,
                schedule,
                slot_due_at=slot_due_at if not _bypass_admission else None,
            )
            if claimed is None:
                return
            await asyncio.to_thread(self._enqueue_schedule_admission_sync, claimed, adm_meta)
            return

        self._active_schedule_ids.add(schedule_id)
        try:
            async with lock:
                # Adopt the latest in-memory entry in self._schedules without clobbering
                # a fresher last_run_at with a stale snapshot captured before semaphore wait.
                for s in self._schedules:
                    if s["id"] == schedule_id:
                        schedule = s
                        break

                if not _bypass_admission and slot_due_at is not None:
                    mem_last = _parse_dt(schedule.get("last_run_at"))
                    if mem_last is not None and mem_last >= slot_due_at:
                        logger.info(
                            "[scheduler] Schedule %s: slot %s already claimed in lock (last_run_at=%s), skipping",
                            schedule_id,
                            slot_due_at.isoformat(),
                            schedule.get("last_run_at"),
                        )
                        return

                # Immediately verify & update last_run_at under file lock to prevent re-triggering
                now_iso = _now_utc().isoformat()
                claimed = await asyncio.to_thread(
                    self._record_run_start_sync,
                    schedule_id,
                    now_iso,
                    schedule,
                    slot_due_at=slot_due_at if not _bypass_admission else None,
                )
                if claimed is None:
                    logger.info(
                        "[scheduler] Schedule %s: slot %s already claimed on disk, skipping",
                        schedule_id,
                        slot_due_at.isoformat() if slot_due_at else "?",
                    )
                    return
                schedule = claimed

                await self._execute_native(schedule)
        finally:
            self._active_schedule_ids.discard(schedule_id)

    async def run_manual(self, schedule: dict[str, Any], *, triggered_at: str) -> None:
        """手动立即触发：加同一把 schedule_id 锁防并发重入，不改正常调度周期。"""
        schedule_id = schedule["id"]
        lock = self._get_schedule_lock(schedule_id)
        self._active_schedule_ids.add(schedule_id)
        try:
            async with lock:
                await self._execute_native(schedule, triggered_at=triggered_at)
        finally:
            self._active_schedule_ids.discard(schedule_id)

    async def _execute_native(
        self, schedule: dict[str, Any], *, triggered_at: str | None = None
    ) -> None:
        """frago 自己执行，跑完按通知回路决定要不要说话。

        ``triggered_at`` 只有手动触发时才给：手动那一次不推进 ``last_run_at``（不改
        正常周期），执行记录上的时间要是不另给，记下的就会是上一次按周期跑的时间。
        """
        from frago.server.services import schedule_executor as ex

        schedule_id = schedule["id"]
        prev = {
            "last_digest": schedule.get("last_digest"),
            "consecutive_failures": schedule.get("consecutive_failures", 0),
        }

        exec_schedule = dict(schedule)
        exec_schedule["_triggered_at"] = triggered_at or schedule.get("last_run_at") or _now_utc().isoformat()
        exec_schedule["_seq"] = max(
            int(schedule.get("run_count") or 0),
            len(schedule.get("history") or []) + (1 if triggered_at is not None else 0),
            1,
        )

        try:
            outcome = await ex.run_scheduled(exec_schedule)
        except Exception as e:  # noqa: BLE001 — 一个任务炸掉不该带走调度循环
            logger.exception("[scheduler] %s native execution crashed", schedule_id)
            outcome = ex.RunOutcome(ok=False, kind=schedule.get("kind", "?"), error=str(e))

        decision = ex.decide_notification(schedule, outcome, prev)
        notify_result: dict[str, Any] = {"status": "skipped", "reason": decision.reason}
        if decision.should:
            notify_result = await asyncio.to_thread(
                ex.deliver, schedule, decision.text, self._pa_enqueue
            )
            if notify_result.get("status") == "queued":
                notify_result = await self._enqueue_notice(schedule, decision.text)
            if notify_result.get("status") == "error":
                notify_err = str(
                    notify_result.get("error") or notify_result.get("reason") or "unknown delivery error"
                )[:300]
                notify_target = str(
                    notify_result.get("target") or (schedule.get("notify") or {}).get("to") or "default"
                )
                prior_nf = int(schedule.get("consecutive_notify_failures") or 0) + 1
                logger.error(
                    "[scheduler] notify delivery failed schedule_id=%s name=%s target=%s consecutive=%d reason=%s",
                    schedule_id,
                    schedule.get("name") or schedule_id,
                    notify_target,
                    prior_nf,
                    notify_err,
                )
                if (
                    notify_target != "pa"
                    and prior_nf in ex.FAILURE_ESCALATION_POINTS
                    and self._pa_enqueue
                ):
                    try:
                        esc = await self._enqueue_notice(
                            schedule,
                            f"⚠️ 定时任务「{schedule.get('name') or schedule_id}」通知推送失败"
                            f"（连续 {prior_nf} 次，目标={notify_target}）：{notify_err}",
                        )
                        if esc.get("status") != "ok":
                            logger.error(
                                "[scheduler] failed to escalate notify failure to PA schedule_id=%s reason=%s",
                                schedule_id,
                                esc.get("error") or "unknown",
                            )
                    except Exception as exc:  # noqa: BLE001
                        logger.warning(
                            "[scheduler] failed to escalate notify failure schedule_id=%s: %s",
                            schedule_id,
                            exc,
                        )

        # 状态写回：成功清零失败计数并推进指纹，失败只累加计数、指纹不动
        # （指纹代表「上一次成功的样子」，失败没有样子可言）。
        await asyncio.to_thread(
            self._write_native_result_sync,
            schedule_id,
            schedule,
            outcome,
            decision,
            notify_result,
            triggered_at,
        )

        logger.info(
            "[scheduler] %s (%s) → %s in %dms; notify=%s (%s)",
            schedule_id, schedule.get("kind"), "ok" if outcome.ok else "FAILED",
            outcome.duration_ms, notify_result.get("status"), decision.reason,
        )

    async def _enqueue_notice(self, schedule: dict[str, Any], text: str) -> dict[str, Any]:
        """把一条通知投给 PA 读。agent 在这里是消费者，不是执行链路的一环。"""
        if not self._pa_enqueue:
            return {
                "status": "error",
                "target": "pa",
                "error": "PA message queue unavailable",
            }
        schedule_id = str(schedule.get("id") or "unknown")
        payload: dict[str, Any] = {
            "type": "schedule_notice",
            "msg_id": f"schnotice_{uuid.uuid4().hex[:8]}",
            "schedule_id": schedule_id,
            "schedule_name": str(schedule.get("name") or schedule_id),
            "channel": schedule.get("reply_channel") or "schedule",
            "prompt": text,
            "reply_context": schedule.get("reply_context", {}),
        }
        if schedule.get("conv_key"):
            payload["conv_key"] = str(schedule["conv_key"])
            payload["thread_id"] = str(schedule["conv_key"])
        try:
            accepted = await self._pa_enqueue(payload)
        except Exception as exc:  # noqa: BLE001
            logger.exception(
                "[scheduler] enqueue_notice failed schedule_id=%s", schedule_id
            )
            return {"status": "error", "target": "pa", "error": str(exc)}
        if accepted is False:
            logger.error(
                "[scheduler] PA queue rejected schedule notice schedule_id=%s",
                schedule_id,
            )
            return {
                "status": "error",
                "target": "pa",
                "error": "PA queue rejected schedule notice",
            }
        return {"status": "ok", "target": "pa"}
