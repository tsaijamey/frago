"""AgentHarness (tmux) 全域生命周期协调器。

统一收口系统级现存所有 frago-agent-* 承载实例与 CoreAgent 容器实例的生命周期治理，
破除 8093 单进程内存池孤岛，杜绝跨进程异步派发、CLI 唤醒及服务重启遗留会话脱管泄漏。

核心机制：
1. 全域发现：枚举本机全部 frago-agent-* 前缀 tmux 承载与 coreagent_runner 实例；
2. 六道刚性安全保护守卫（Guard 1–6）：
   - Guard 1: 人类终端附着保护（session_attached > 0 绝对豁免）；
   - Guard 2: 宿主借住保护（tmux_target is not None 仅退 shell，严禁 kill-session）；
   - Guard 3: 活跃异步派发单保护（async_dispatch 处于 pending/running/delivering 时，
             target_session_id 与 caller_session_id 双方均刚性豁免）；
   - Guard 4: 待投递消息队列保护（workbench_queue 存在待注入消息时绝对豁免）；
   - Guard 5: 物理忙碌与后台子外壳保护（is_busy 或 shells still running 绝对豁免）；
   - Guard 6: 逐条点名安全关闭铁律（池内委派 WarmSessionPool.evict，池外逐条点名，严禁 kill-server）。
3. 三维安全时间锚点与首次观测安全基线（First-Observed Safety Anchor）：
   - 首次被全域协调器观测到的池外承载必须经历 observed_cooling_grace_secs（默认 120s）
     冷却宽限期，严防服务重启瞬间读到旧文件时间戳误杀刚唤醒会话；
   - 区分一次性后台 Worker 冷却（默认 300s）与普通/工作台会话闲置超时（默认 1800s）。
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import os
import re
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from functools import lru_cache
from typing import Any

from frago.agent_driver.tmux_cmd import (
    build_tmux_argv,
    capture_panes_batch,
    is_readonly_tmux_args,
    should_use_macos_posix_spawn,
)
from frago.init.config_manager import load_config
from frago.ontology.contracts import ontological_action
from frago.ontology.registry import DEFAULT_DOMAIN_REGISTRY
from frago.ontology.runtime import (
    HostResourcePressureLevel,
    build_probe_harness_lifecycle_contract,
    build_reclaim_harness_contract,
    resolve_idle_reclaim_cooling_secs,
)
from frago.server.services.io_pool import get_shared_io_executor
from frago.session.adapters.kernel_adapters import (
    HarnessIdleVerdict,
    get_kernel_session_adapter,
)

logger = logging.getLogger(__name__)


@lru_cache(maxsize=1)
def _get_probe_harness_lifecycle_contract() -> Any:
    return build_probe_harness_lifecycle_contract()


@lru_cache(maxsize=1)
def _get_reclaim_harness_contract() -> Any:
    return build_reclaim_harness_contract()


@lru_cache(maxsize=1)
def _coordinator_initiator() -> Any:
    return DEFAULT_DOMAIN_REGISTRY.create(
        "PrimarySchedulerRole",
        bearer_id="system:harness-lifecycle-coordinator",
        context_id="global:harness-lifecycle",
        role_kind="primary_scheduler",
    )


def _harness_target(harness: TmuxHarnessMeta) -> Any:
    return DEFAULT_DOMAIN_REGISTRY.create(
        "AgentHarness",
        uid=f"harness:{harness.name}",
        resource_kind="agent_harness",
    )

_PREFIX = "frago-agent-"
_SCAN_INTERVAL_S = 60.0
_SHELL_NAMES = frozenset(
    {
        "zsh",
        "bash",
        "sh",
        "fish",
        "dash",
        "ksh",
        "tcsh",
        "csh",
        "login",
        "-zsh",
        "-bash",
        "nu",
        "xonsh",
        "pwsh",
    }
)
_AGENT_PROCESS_NAMES = frozenset({"claude", "codex", "opencode", "agy", "frago-core", "node"})
_DEFAULT_BLOCKING_PROMPT_GRACE_SECS = 105.0
_BLOCKING_TUI_PROMPT_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("grant_requested_permission", re.compile(r"Grant requested permission\?", re.IGNORECASE)),
    (
        "interrupted_what_should_do",
        re.compile(r"Interrupted\s*[·•\-]\s*What should .*? do instead\?", re.IGNORECASE),
    ),
)


def _detect_blocking_tui_prompt(pane_text: str) -> str | None:
    """在窗格末尾若干行识别确定性阻塞 TUI 提示（如权限审批菜单或中断询问）。"""
    if not pane_text:
        return None
    tail_lines = [ln.strip() for ln in pane_text.splitlines() if ln.strip()][-25:]
    if not tail_lines:
        return None
    tail_text = "\n".join(tail_lines)
    for label, pattern in _BLOCKING_TUI_PROMPT_PATTERNS:
        if pattern.search(tail_text):
            return label
    return None


def _collect_process_table() -> dict[int, tuple[int, str, bool]]:
    """采集本机进程表，返回 ``pid -> (ppid, comm_lower, is_zombie)``。"""
    table: dict[int, tuple[int, str, bool]] = {}
    try:
        import psutil

        for proc in psutil.process_iter(["pid", "ppid", "status", "name"]):
            try:
                info = proc.info
                pid = int(info["pid"])
                ppid = int(info.get("ppid") or 0)
                raw_name = str(info.get("name") or "")
                comm = os.path.basename(raw_name).lstrip("-").lower()
                status = str(info.get("status") or "").lower()
                is_zombie = status == getattr(psutil, "STATUS_ZOMBIE", "zombie") or status.startswith("z")
                table[pid] = (ppid, comm, is_zombie)
            except (psutil.Error, KeyError, TypeError, ValueError):
                continue
        if table:
            return table
    except Exception:  # noqa: BLE001
        pass

    try:
        proc = subprocess.run(
            ["ps", "-eo", "pid=,ppid=,stat=,comm="],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        for line in proc.stdout.splitlines():
            parts = line.strip().split(None, 3)
            if len(parts) < 4:
                continue
            try:
                pid = int(parts[0])
                ppid = int(parts[1])
            except ValueError:
                continue
            stat = parts[2].upper()
            comm = os.path.basename(parts[3].strip()).lstrip("-").lower()
            is_zombie = "Z" in stat
            table[pid] = (ppid, comm, is_zombie)
    except (OSError, subprocess.SubprocessError) as err:
        logger.debug("ps process scan failed: %s", err)
    return table


def _detect_active_child_pids(
    root_pid: int,
    *,
    pane_command: str = "",
    process_table: dict[int, tuple[int, str, bool]] | None = None,
) -> list[int]:
    """探测给定 ``root_pid`` 下活跃的非僵尸后代进程 PID 列表。

    支持传入单轮预采集的 ``process_table`` 快照（避免每轮 2N~3N 次全机进程表扫描）。
    tmux 创建会话时通常先起 login shell（zsh/bash），再在 shell 内拉起 CLI 智能体。
    若 ``root_pid`` 本身是 shell 且仅有一个匹配智能体的直接子进程，则先下钻一层到该
    智能体根进程，再枚举其后代子进程；这样既能防止卡死的智能体本身被误判为「shell 的
    活跃子进程」，又能对真实运行中的长耗时工具子进程（pytest/sleep/make 等）保持
    100% 识别与豁免。
    """
    if root_pid <= 0:
        return []
    table = process_table if process_table is not None else _collect_process_table()
    if root_pid not in table:
        return []

    children_map: dict[int, list[tuple[int, str]]] = {}
    for pid, (ppid, comm, is_zombie) in table.items():
        if is_zombie or pid == root_pid:
            continue
        children_map.setdefault(ppid, []).append((pid, comm))

    _, root_comm, _ = table[root_pid]
    direct = children_map.get(root_pid, [])
    if not direct:
        return []

    target_root = root_pid
    pane_cmd_lower = os.path.basename((pane_command or "").strip()).lstrip("-").lower()
    if root_comm in _SHELL_NAMES and len(direct) == 1:
        only_pid, only_comm = direct[0]
        if (
            only_comm in _AGENT_PROCESS_NAMES
            or (pane_cmd_lower and pane_cmd_lower == only_comm)
            or (pane_cmd_lower in _AGENT_PROCESS_NAMES)
        ):
            target_root = only_pid

    descendants: list[int] = []
    stack = [pid for pid, _ in children_map.get(target_root, [])]
    seen: set[int] = set()
    while stack:
        cur = stack.pop()
        if cur in seen:
            continue
        seen.add(cur)
        descendants.append(cur)
        for child_pid, _ in children_map.get(cur, []):
            if child_pid not in seen:
                stack.append(child_pid)
    return sorted(descendants)

# 测试隔离钩子：允许单测拦截底层 tmux 执行与进程命令获取
_tmux_executor_override: Callable[..., str] | None = None


def _run_tmux(*args: str) -> str:
    """底层调用 tmux 命令，统一走 ``build_tmux_argv``（100% 尊重 ``FRAGO_TMUX_SOCKET``）。"""
    if _tmux_executor_override is not None:
        return _tmux_executor_override(*args)
    argv = build_tmux_argv(*args)
    use_posix = should_use_macos_posix_spawn(argv, readonly=is_readonly_tmux_args(args))
    try:
        proc = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
            close_fds=not use_posix,
        )
        return proc.stdout.strip()
    except (OSError, subprocess.SubprocessError) as err:
        logger.debug("tmux command %s failed: %s", args, err)
        return ""


def _run_tmux_checked(*args: str) -> tuple[bool, str]:
    """执行 tmux 命令并返回 ``(是否成功, stdout)``。"""
    if _tmux_executor_override is not None:
        try:
            return True, _tmux_executor_override(*args)
        except (OSError, subprocess.SubprocessError) as err:
            logger.debug("tmux override command %s failed: %s", args, err)
            return False, ""
    argv = build_tmux_argv(*args)
    use_posix = should_use_macos_posix_spawn(argv, readonly=is_readonly_tmux_args(args))
    try:
        proc = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
            close_fds=not use_posix,
        )
        return proc.returncode == 0, proc.stdout.strip()
    except (OSError, subprocess.SubprocessError) as err:
        logger.debug("tmux command %s failed: %s", args, err)
        return False, ""


@dataclass(frozen=True)
class TmuxHarnessMeta:
    """物理承载实例元数据。"""

    name: str
    session_id: str
    kernel: str
    created_epoch_secs: float
    attached_clients: int
    pane_command: str = ""
    pane_pid: int | None = None
    pane_text: str = ""
    is_borrowed: bool = False


@dataclass(frozen=True)
class GuardVerdict:
    """安全守卫评估裁决。"""

    is_protected: bool
    guard_name: str = ""
    reason: str = ""


class AgentHarnessLifecycleCoordinator:
    """全域 AgentHarness 生命周期协调器（单例）。"""

    _instance: AgentHarnessLifecycleCoordinator | None = None

    def __init__(self, *, scan_interval_s: float = _SCAN_INTERVAL_S) -> None:
        self._scan_interval_s = scan_interval_s
        self._task: asyncio.Task[None] | None = None
        # 首次观测时间基线字典：harness_name -> float (epoch seconds)
        self._observed_tracker: dict[str, float] = {}
        # 窗格文本连续无变化追踪：harness_name -> (sha256_hex, unchanged_scans, first_seen_hash_epoch)
        self._pane_hash_tracker: dict[str, tuple[str, int, float]] = {}
        # 死锁告警去重时间账本：session_id -> last_alert_epoch
        self._wedged_alerted_at: dict[str, float] = {}
        # 已按选项 A 完成死锁收口的承载集合（避免每分钟重复刷写本体/重复入队）
        self._wedged_reconciled: set[str] = set()
        # 单轮扫描顶部预采集的进程表快照（供整轮全部会话复用，2N~3N -> 1 次全机扫描）
        self._round_process_table: dict[int, tuple[int, str, bool]] | None = None

    @classmethod
    def get_instance(cls) -> AgentHarnessLifecycleCoordinator:
        if cls._instance is None:
            cls._instance = cls()
        return cls._instance

    async def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._task = asyncio.create_task(self._loop())
        logger.info(
            "AgentHarnessLifecycleCoordinator started (scan interval: %.0fs)",
            self._scan_interval_s,
        )

    async def stop(self) -> None:
        if self._task is None:
            return
        self._task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await self._task
        self._task = None

    def _current_pressure_state(self) -> str:
        """Read current HostResourcePressureState (~R) for dynamic cooling adjustment."""
        try:
            from frago.resource_boundary.admission import resolve_current_pressure_context

            return resolve_current_pressure_context(allow_live_sample=False).pressure_state
        except Exception:
            return HostResourcePressureLevel.L0_NORMAL.value

    def _effective_scan_interval(self) -> float:
        state = self._current_pressure_state()
        if state in (
            HostResourcePressureLevel.L2_THROTTLE.value,
            HostResourcePressureLevel.L3_CRITICAL.value,
        ):
            return min(self._scan_interval_s, 5.0)
        if state == HostResourcePressureLevel.L1_WARNING.value:
            return min(self._scan_interval_s, 15.0)
        return self._scan_interval_s

    async def _loop(self) -> None:
        while True:
            await asyncio.sleep(self._effective_scan_interval())
            try:
                await self.scan_once()
            except Exception as e:  # 单轮异常不拖垮全局循环
                logger.warning("AgentHarnessLifecycleCoordinator loop scan failed: %s", e)

    async def scan_once(self) -> list[dict[str, Any]]:
        """执行单轮全域承载发现、守卫检查与安全回收。"""
        cfg = load_config().webui_sessions
        if not getattr(cfg, "global_reclaim_enabled", True):
            # 若配置显式关闭全域回收，安全回退至仅回收热池内部
            from frago.server.services.ui_session_runner import get_runner

            timeout_s = float(cfg.idle_timeout_secs)
            evicted = await asyncio.to_thread(get_runner().evict_idle, timeout_s)
            return [{"harness": sid, "status": "evicted_pool_fallback"} for sid in evicted]

        return await asyncio.to_thread(self._scan_and_reclaim_sync, cfg)

    def _scan_and_reclaim_sync(self, cfg: Any) -> list[dict[str, Any]]:
        with contextlib.suppress(Exception):
            from frago.session.async_dispatch import reconcile_superseded_dispatch_jobs

            reconcile_superseded_dispatch_jobs()

        now = time.time()
        discovered = self.discover_harnesses()
        results: list[dict[str, Any]] = []

        raw_forensic_ttl = getattr(cfg, "wedged_forensic_ttl_secs", 86400)
        wedged_forensic_ttl_secs = (
            float(raw_forensic_ttl)
            if isinstance(raw_forensic_ttl, (int, float))
            and not isinstance(raw_forensic_ttl, bool)
            else 86400.0
        )
        if wedged_forensic_ttl_secs > 0:
            results.extend(
                self._reap_expired_wedged_forensic_sessions(
                    now=now,
                    ttl_secs=wedged_forensic_ttl_secs,
                )
            )

        base_idle_timeout_secs = float(getattr(cfg, "idle_timeout_secs", 1800))
        base_worker_timeout_secs = float(getattr(cfg, "worker_idle_timeout_secs", 300))
        base_grace_secs = float(getattr(cfg, "observed_cooling_grace_secs", 120))

        pressure_state = self._current_pressure_state()
        idle_timeout_secs, grace_secs = resolve_idle_reclaim_cooling_secs(
            pressure_state,
            is_worker=False,
            default_normal_secs=base_idle_timeout_secs,
            default_worker_secs=base_worker_timeout_secs,
            default_grace_secs=base_grace_secs,
        )
        worker_timeout_secs, _ = resolve_idle_reclaim_cooling_secs(
            pressure_state,
            is_worker=True,
            default_normal_secs=base_idle_timeout_secs,
            default_worker_secs=base_worker_timeout_secs,
            default_grace_secs=base_grace_secs,
        )

        active_names = {h.name for h in discovered}
        active_sids = {h.session_id for h in discovered}
        # 同步修剪已自然消亡的会话追踪记录，防止内存泄漏
        for k in [k for k in self._observed_tracker if k not in active_names]:
            self._observed_tracker.pop(k, None)
        for k in [k for k in self._pane_hash_tracker if k not in active_names]:
            self._pane_hash_tracker.pop(k, None)
        self._wedged_reconciled.intersection_update(active_names)
        for sid in [s for s in self._wedged_alerted_at if s not in active_sids]:
            self._wedged_alerted_at.pop(sid, None)

        # 单轮顶部仅采集 1 次全机进程表快照，供整轮所有会话的僵尸/死锁/守卫检查复用（2N~3N -> 1）
        has_any_pid = any(h.pane_pid is not None and h.pane_pid > 0 for h in discovered)
        self._round_process_table = _collect_process_table() if has_any_pid else None
        try:
            for harness in discovered:
                _, unchanged_scans, first_hash_ts = self._update_pane_hash_tracker(harness, now)

                completion_done = False
                idle_verdict: HarnessIdleVerdict | None = None
                if harness.attached_clients == 0 and harness.name.startswith(_PREFIX):
                    try:
                        adapter = get_kernel_session_adapter(harness.kernel)
                        completion_done = bool(
                            adapter.probe_turn_completion(harness.session_id).done
                        )
                    except Exception:  # noqa: BLE001
                        completion_done = False
                    with contextlib.suppress(Exception):
                        adapter = get_kernel_session_adapter(harness.kernel)
                        idle_verdict = adapter.probe_harness_idle(
                            harness.session_id, harness.pane_text
                        )

                    # 类型 1：已交付僵尸 running 自动收敛为 completed（优先于空闲回收）
                    if completion_done:
                        zombie_res = self._try_settle_completed_zombie(
                            harness,
                            now=now,
                            idle_verdict=idle_verdict,
                        )
                        if zombie_res is not None:
                            results.append(zombie_res)

                    # 类型 3（选项 A）：四重守卫成立的真死锁保守告警保全现场 + 解锁后续队列
                    wedged_res = self._evaluate_and_handle_wedged_backstop(
                        harness,
                        now=now,
                        cfg=cfg,
                        completion_done=completion_done,
                        idle_verdict=idle_verdict,
                        unchanged_scans=unchanged_scans,
                        first_hash_ts=first_hash_ts,
                    )
                    if wedged_res is not None:
                        results.append(wedged_res)
                        continue

                # 1–3. 经 `probe_harness_lifecycle` 本体契约护栏执行六大守卫与空闲时长裁决
                threshold = self._resolve_timeout_threshold(
                    harness.session_id,
                    default_timeout=idle_timeout_secs,
                    worker_timeout=worker_timeout_secs,
                    harness=harness,
                )
                probe_res = self.probe_harness_lifecycle(
                    harness,
                    now_ts=now,
                    grace_secs=grace_secs,
                    threshold=threshold,
                )
                if probe_res["state"] == "protected":
                    guard = probe_res["guard"]
                    logger.debug(
                        "Harness %s (sid=%s) protected by %s: %s",
                        harness.name,
                        harness.session_id,
                        guard.guard_name,
                        guard.reason,
                    )
                    continue
                if probe_res["state"] != "evictable":
                    continue
                idle_age = float(probe_res["idle_age"])

                reclaimed = self.reclaim_harness(
                    harness,
                    is_protected=False,
                    is_busy=False,
                    lifecycle_state="evictable",
                )
                results.append(reclaimed)
                if reclaimed.get("ok"):
                    self._observed_tracker.pop(harness.name, None)
                    self._pane_hash_tracker.pop(harness.name, None)
                    self._wedged_reconciled.discard(harness.name)
                    self._wedged_alerted_at.pop(harness.session_id, None)
                    logger.info(
                        "Reclaimed idle harness %s (sid=%s, idle=%.1fs >= %.1fs, via=%s)",
                        harness.name,
                        harness.session_id,
                        idle_age,
                        threshold,
                        reclaimed.get("via"),
                    )
        finally:
            self._round_process_table = None

        return results

    def discover_harnesses(self) -> list[TmuxHarnessMeta]:
        """全域发现本机存活的 frago-agent-* 承载实例与 CoreAgent 容器实例。

        使用单条 ``list-sessions`` + 单条 ``list-panes -a`` + 并发抓屏线程池，
        将 2N+1 串行子进程开销压至 2 + 并发抓屏。
        """
        from frago.server.services import tmux_sessions_service as tss

        lines = _run_tmux(
            "list-sessions",
            "-F",
            "#{session_name}\t#{session_created}\t#{session_attached}\t#{@frago_sid}",
        ).splitlines()

        candidates: list[tuple[str, float, int, str]] = []
        for line in lines:
            raw = line.strip()
            if not raw:
                continue
            parts = raw.split("\t") if "\t" in raw else raw.split()
            if len(parts) < 3:
                continue
            name, created_str, attached_str = parts[0].strip(), parts[1].strip(), parts[2].strip()
            if not name.startswith(_PREFIX):
                continue
            try:
                created_epoch = float(created_str)
            except ValueError:
                created_epoch = time.time()
            try:
                attached_count = int(attached_str)
            except ValueError:
                attached_count = 0
            sid_tag = parts[3].strip() if len(parts) >= 4 else ""
            candidates.append((name, created_epoch, attached_count, sid_tag))

        if not candidates:
            return []

        # 单条 list-panes -a 一次性拉齐全部承载窗格的前台命令与 PID（替代 N 次串行 list-panes）
        pane_meta_by_name: dict[str, tuple[str, int | None]] = {}
        pane_lines = _run_tmux(
            "list-panes",
            "-a",
            "-F",
            "#{session_name}\t#{pane_current_command}\t#{pane_pid}",
        ).splitlines()
        for pline in pane_lines:
            raw_p = pline.strip()
            if not raw_p:
                continue
            p_parts = raw_p.split("\t") if "\t" in raw_p else raw_p.split()
            if len(p_parts) < 2:
                continue
            pname = p_parts[0].strip()
            if not pname or pname in pane_meta_by_name:
                continue
            pcmd = p_parts[1].strip()
            ppid: int | None = None
            if len(p_parts) >= 3:
                with contextlib.suppress(ValueError):
                    ppid = int(p_parts[2].strip())
            pane_meta_by_name[pname] = (pcmd, ppid)

        # 批量抓屏（生产走分批 capture_panes_batch 消除并发 __fork；测试覆写复用常驻有界 I/O 池）
        cand_names = [c[0] for c in candidates]
        pane_ansi_by_name: dict[str, str] = {}
        if _tmux_executor_override is None:
            raw_panes = capture_panes_batch(cand_names, timeout=5.0, native_client=False)
            pane_ansi_by_name = {n: v.strip() for n, v in raw_panes.items()}
        elif len(cand_names) == 1:
            n = cand_names[0]
            pane_ansi_by_name[n] = _run_tmux("capture-pane", "-p", "-e", "-t", n)
        else:
            pool = get_shared_io_executor()
            futures = [pool.submit(_run_tmux, "capture-pane", "-p", "-e", "-t", n) for n in cand_names]
            pane_ansi_by_name = {
                n: f.result() for n, f in zip(cand_names, futures, strict=True)
            }

        harnesses: list[TmuxHarnessMeta] = []
        for name, created_epoch, attached_count, sid_tag in candidates:
            pane_ansi = pane_ansi_by_name.get(name, "")
            pane_text = tss._plain(pane_ansi) if hasattr(tss, "_plain") else pane_ansi
            label = name[len(_PREFIX) :]

            session_id = sid_tag or tss._resolve_session_id(label, pane_text) or label
            kernel = tss._detect_session_kernel(session_id)
            pane_cmd, pane_pid = pane_meta_by_name.get(name, ("", None))

            # 检查是否为借住模式宿主
            is_borrowed = False
            pooled_session = self._find_pooled_session(session_id)
            if pooled_session is not None:
                is_borrowed = getattr(pooled_session, "tmux_target", None) is not None

            harnesses.append(
                TmuxHarnessMeta(
                    name=name,
                    session_id=session_id,
                    kernel=kernel,
                    created_epoch_secs=created_epoch,
                    attached_clients=attached_count,
                    pane_command=pane_cmd,
                    pane_pid=pane_pid,
                    pane_text=pane_text,
                    is_borrowed=is_borrowed,
                )
            )

        return harnesses

    def evaluate_guards(self, harness: TmuxHarnessMeta) -> GuardVerdict:
        """评估六大刚性安全守卫，任一守卫触发即绝对豁免回收。"""
        # Guard 1: 人类在场与终端附着保护
        if harness.attached_clients > 0:
            return GuardVerdict(
                is_protected=True,
                guard_name="Guard 1 (Human Presence)",
                reason=f"Attached clients: {harness.attached_clients}",
            )

        # Guard 2: 借住模式宿主窗口保护（由销毁策略分流，非 frago-agent- 承载已被前缀过滤）
        if not harness.name.startswith(_PREFIX):
            return GuardVerdict(
                is_protected=True,
                guard_name="Guard 2 (Host Borrowing)",
                reason="Harness does not bear frago-agent- prefix",
            )

        # Guard 3: 活跃异步派发单双向保护（执行方 target 与调用方 caller 均保护）
        if self._is_async_dispatch_active(harness.session_id):
            return GuardVerdict(
                is_protected=True,
                guard_name="Guard 3 (Active Async Dispatch)",
                reason="Session has pending/running dispatch jobs as caller or target",
            )

        # Guard 4: 待投递消息队列保护
        if self._has_pending_workbench_queue(harness.session_id):
            return GuardVerdict(
                is_protected=True,
                guard_name="Guard 4 (Pending Workbench Queue)",
                reason="Session has pending un-injected workbench messages",
            )

        # Guard 5: 物理忙碌与后台运行子外壳保护
        # 先查内存热池是否正有活跃驱动线程在执行中（超时后滞留的 busy/timed_out 交由下方权威探针核验）
        from frago.server.services.ui_session_runner import is_session_actively_driven

        pooled = self._find_pooled_session(harness.session_id)
        if pooled is not None and is_session_actively_driven(pooled):
            return GuardVerdict(
                is_protected=True,
                guard_name="Guard 5 (Pool Busy)",
                reason="In-memory pooled session is currently busy",
            )

        if self._is_coreagent_runner_busy(harness.session_id):
            return GuardVerdict(
                is_protected=True,
                guard_name="Guard 5 (CoreAgent Runner Busy)",
                reason="Resident coreagent_runner reports busy or queued turns",
            )

        if self._has_active_child_processes(harness):
            return GuardVerdict(
                is_protected=True,
                guard_name="Guard 5 (OS Child Processes)",
                reason="Active OS descendant processes detected under harness pane",
            )

        # 调内核适配器探针
        try:
            adapter = get_kernel_session_adapter(harness.kernel)
            idle_verdict: HarnessIdleVerdict = adapter.probe_harness_idle(
                harness.session_id, harness.pane_text
            )
            if idle_verdict.has_running_subshells:
                return GuardVerdict(
                    is_protected=True,
                    guard_name="Guard 5 (Subshells Running)",
                    reason=f"Background subshells running: {idle_verdict.detail}",
                )
            if idle_verdict.is_busy or not idle_verdict.is_terminal_idle:
                return GuardVerdict(
                    is_protected=True,
                    guard_name="Guard 5 (Harness Busy)",
                    reason=f"Physical harness busy: {idle_verdict.detail}",
                )
        except Exception as err:
            # 判不出忙就当忙，宁可少关一个也不误杀
            return GuardVerdict(
                is_protected=True,
                guard_name="Guard 5 (Probe Error Fallback)",
                reason=f"Adapter probe raised exception: {err}",
            )

        return GuardVerdict(is_protected=False)

    def compute_harness_idle_age(
        self,
        harness: TmuxHarnessMeta,
        *,
        now: float,
        grace_secs: float,
    ) -> float | None:
        """基于三维时间锚点融合算法与首次观测安全基线计算承载静默空闲时长。"""
        session_id = harness.session_id

        # 坏壳特殊收口分支：窗格已完全退回登录 shell，且无未决派发
        is_dead_shell = harness.pane_command.lower() in _SHELL_NAMES

        # 检查业务轮次是否已终结
        try:
            adapter = get_kernel_session_adapter(harness.kernel)
            completion = adapter.probe_turn_completion(session_id)
            if not completion.done and not is_dead_shell:
                # 轮次未完且不是已退 shell 空壳 → 不算空闲
                return None
        except Exception:
            if not is_dead_shell:
                return None

        # 汇总所有可用活动时间锚点（暖池、coreagent 常驻运行器、历史派发完成时刻、窗格创建、转录修改）
        # 取最大值作为最新活动基准，防止历史已完成派发单的时间戳覆盖工作台后续人工唤醒与写入。
        pooled = self._find_pooled_session(session_id)
        pooled_ts: float | None = None
        if pooled is not None:
            last_active = getattr(pooled, "last_active_at", None)
            if last_active is None:
                return None
            pooled_ts = last_active.timestamp()

        runner_ts = self._get_coreagent_runner_touched_at(session_id)
        completed_dispatch_ts = self._get_latest_dispatch_completion_ts(session_id)
        created_at_ts = harness.created_epoch_secs
        transcript_ts = self._get_transcript_mtime(session_id, harness.kernel)

        activity_candidates = [
            ts
            for ts in (
                pooled_ts,
                runner_ts,
                completed_dispatch_ts,
                created_at_ts,
                transcript_ts,
            )
            if ts is not None
        ]
        last_active_ts = max(activity_candidates) if activity_candidates else created_at_ts

        # 若为纯池外遗留实例，或虽有历史已完成派发记录但此后又出现了更新的活动，
        # 必须走首次观测安全冷却宽限期，避免重启或刚唤醒就被误杀。
        has_newer_activity_after_dispatch = (
            completed_dispatch_ts is not None and last_active_ts > completed_dispatch_ts
        )
        if pooled_ts is None and runner_ts is None and (
            completed_dispatch_ts is None or has_newer_activity_after_dispatch
        ):
            first_observed = self._observed_tracker.setdefault(harness.name, now)
            cooling_duration = now - first_observed

            # 刚重启安全冷却宽限期：任何首次被观测到的池外实例，必须至少在本机稳定被连续观测满 grace_secs
            if cooling_duration < grace_secs:
                logger.debug(
                    "Harness %s in cooling grace period (%.1fs < %.1fs), deferred",
                    harness.name,
                    cooling_duration,
                    grace_secs,
                )
                return None

            measured_idle = now - last_active_ts
            # 安全下界约束：空闲时长不得大于自首次被观测以来的时间，除非有确凿元数据
            return max(0.0, min(measured_idle, cooling_duration + (now - created_at_ts)))

        return max(0.0, now - last_active_ts)

    def probe_harness_lifecycle(
        self,
        harness: TmuxHarnessMeta,
        *,
        now_ts: float,
        grace_secs: float = 120.0,
        threshold: float = 1800.0,
    ) -> dict[str, Any]:
        """受 `probe_harness_lifecycle` 本体契约护栏约束的只读生命周期评估入口。"""
        contract = _get_probe_harness_lifecycle_contract()

        @ontological_action(contract)
        def _exec(
            *,
            initiator: Any,
            target: Any,
            harness_id: str,
            session_id: str,
            now_ts: float,
        ) -> dict[str, Any]:
            _ = (initiator, target, harness_id, session_id)
            guard = self.evaluate_guards(harness)
            if guard.is_protected:
                return {
                    "state": "protected",
                    "guard": guard,
                    "idle_age": 0.0,
                }
            idle_age = self.compute_harness_idle_age(
                harness, now=float(now_ts), grace_secs=grace_secs
            )
            if idle_age is None:
                return {
                    "state": "cooling",
                    "guard": guard,
                    "idle_age": None,
                }
            state = "evictable" if idle_age >= threshold else "cooling"
            return {
                "state": state,
                "guard": guard,
                "idle_age": idle_age,
            }

        return _exec(
            initiator=_coordinator_initiator(),
            target=_harness_target(harness),
            harness_id=harness.name,
            session_id=harness.session_id,
            now_ts=float(now_ts),
        )

    def reclaim_harness(
        self,
        harness: TmuxHarnessMeta,
        *,
        is_protected: bool = False,
        is_busy: bool = False,
        lifecycle_state: str = "evictable",
    ) -> dict[str, Any]:
        """Guard 6 逐条点名安全关闭铁律（受 `reclaim_harness` 本体契约护栏保护，永不强杀忙碌会话）。"""
        from frago.server.services.ui_session_runner import get_runner

        runner = get_runner()
        session_id = harness.session_id
        pool = getattr(runner, "_pool", None)
        in_pool = pool is not None and hasattr(pool, "has") and pool.has(session_id)
        if in_pool:
            strategy = "pool_evict"
        elif harness.is_borrowed:
            strategy = "borrowed_quit"
        else:
            strategy = "named_kill"

        contract = _get_reclaim_harness_contract()

        @ontological_action(contract)
        def _exec_reclaim(
            *,
            initiator: Any,
            target: Any,
            harness_id: str,
            session_id: str,
            strategy: str,
            is_protected: bool,
            is_busy: bool,
            lifecycle_state: str,
            is_borrowed: bool,
            kill_server: bool,
        ) -> dict[str, Any]:
            _ = (
                initiator,
                target,
                harness_id,
                is_protected,
                is_busy,
                lifecycle_state,
                is_borrowed,
                kill_server,
            )
            # 若在热池内，委派热池安全驱逐（同步清理内部内存状态）
            if strategy == "pool_evict":
                evicted = runner.evict(session_id)
                return {
                    "harness": harness.name,
                    "session_id": session_id,
                    "ok": bool(evicted),
                    "via": "warm_pool",
                }

            # 若在 coreagent_runner 中有句柄，先停止
            if session_id.startswith("core_"):
                try:
                    from frago.server.services import coreagent_runner

                    stopped = coreagent_runner.stop(session_id, by="全域生命周期协调器")
                    if stopped.get("stopped"):
                        return {
                            "harness": harness.name,
                            "session_id": session_id,
                            "ok": True,
                            "via": "coreagent_runner",
                        }
                except Exception as e:
                    logger.debug("coreagent_runner.stop failed for %s: %s", session_id, e)

            # 借住模式宿主窗口：只发送退出键序列，严禁 kill-session
            if strategy == "borrowed_quit":
                self._quit_borrowed_harness(harness)
                return {
                    "harness": harness.name,
                    "session_id": session_id,
                    "ok": True,
                    "via": "borrowed_quit",
                }

            # 池外实例：逐条点名关闭
            out = _run_tmux("kill-session", "-t", harness.name)
            ok = not _run_tmux("has-session", "-t", harness.name)
            return {
                "harness": harness.name,
                "session_id": session_id,
                "ok": ok,
                "via": "tmux_named_kill",
                "output": out,
            }

        return _exec_reclaim(
            initiator=_coordinator_initiator(),
            target=_harness_target(harness),
            harness_id=harness.name,
            session_id=session_id,
            strategy=strategy,
            is_protected=is_protected,
            is_busy=is_busy,
            lifecycle_state=lifecycle_state,
            is_borrowed=harness.is_borrowed,
            kill_server=False,
        )

    # ── 内部辅助判据方法 ──────────────────────────────────────────────

    def _has_active_child_processes(
        self,
        harness: TmuxHarnessMeta,
        *,
        process_table: dict[int, tuple[int, str, bool]] | None = None,
    ) -> bool:
        """基于真实 OS 进程树判断承载窗格下是否存在活跃的非僵尸子进程（单轮复用进程表快照）。"""
        if harness.pane_pid is None or harness.pane_pid <= 0:
            return False
        table = process_table if process_table is not None else self._round_process_table
        return bool(
            _detect_active_child_pids(
                harness.pane_pid,
                pane_command=harness.pane_command,
                process_table=table,
            )
        )

    def _update_pane_hash_tracker(
        self, harness: TmuxHarnessMeta, now: float
    ) -> tuple[str, int, float]:
        """更新窗格渲染文本 SHA-256 连续无变化次数与首次观测到该哈希的时刻。"""
        digest = hashlib.sha256((harness.pane_text or "").encode("utf-8", errors="replace")).hexdigest()
        prev = self._pane_hash_tracker.get(harness.name)
        if prev is not None and prev[0] == digest:
            entry = (digest, prev[1] + 1, prev[2])
        else:
            entry = (digest, 1, now)
            self._wedged_reconciled.discard(harness.name)
        self._pane_hash_tracker[harness.name] = entry
        return entry

    def _has_alive_dispatch_watcher(self, session_id: str) -> bool:
        """检查该会话作为 target 或 caller 是否仍有存活进程中的异步派发 watcher。"""
        if not session_id:
            return False
        _terminal_statuses = ("completed", "failed", "cancelled", "superseded")
        try:
            from frago.session.async_dispatch import _is_watcher_alive, list_dispatch_jobs

            for jobs in (
                list_dispatch_jobs(target_session_id=session_id),
                list_dispatch_jobs(caller_session_id=session_id),
            ):
                for j in jobs:
                    if j.status in _terminal_statuses:
                        continue
                    if (
                        j.status in ("pending", "running", "delivering")
                        or getattr(j, "delivery_state", None) in ("queued", "delivering")
                    ) and _is_watcher_alive(j):
                        return True
        except Exception as exc:  # noqa: BLE001
            logger.debug("检查派发 watcher 存活失败 session_id=%s: %s", session_id, exc)
        return False

    def _compute_latest_activity_anchor(self, harness: TmuxHarnessMeta) -> float:
        """采集热池、coreagent、转录修改与承载创建等可用最近活跃时间戳最大值。"""
        session_id = harness.session_id
        candidates: list[float] = [harness.created_epoch_secs]
        pooled = self._find_pooled_session(session_id)
        if pooled is not None:
            last_active = getattr(pooled, "last_active_at", None)
            if last_active is not None:
                with contextlib.suppress(Exception):
                    candidates.append(float(last_active.timestamp()))
        runner_ts = self._get_coreagent_runner_touched_at(session_id)
        if runner_ts is not None:
            candidates.append(float(runner_ts))
        transcript_ts = self._get_transcript_mtime(session_id, harness.kernel)
        if transcript_ts is not None:
            candidates.append(float(transcript_ts))
        return max(candidates)

    def _try_settle_completed_zombie(
        self,
        harness: TmuxHarnessMeta,
        *,
        now: float,
        idle_verdict: HarnessIdleVerdict | None,
    ) -> dict[str, Any] | None:
        """类型 1：已交付僵尸 ``running`` 自动收敛为 ``completed``（含派发单打捞）。"""
        sid = harness.session_id
        if not sid:
            return None
        from frago.server.services.ui_session_runner import is_session_actively_driven

        pooled = self._find_pooled_session(sid)
        if pooled is not None and is_session_actively_driven(pooled):
            return None
        if self._is_coreagent_runner_busy(sid):
            return None
        if self._has_active_child_processes(harness):
            return None
        if idle_verdict is not None and (idle_verdict.is_busy or idle_verdict.has_running_subshells):
            return None

        changed = False
        # 1) 优先打捞已完成但卡滞的异步派发单
        with contextlib.suppress(Exception):
            from frago.file_guard import locked_file
            from frago.server.services import callback_inbox_dispatcher
            from frago.session.async_dispatch import (
                _is_watcher_alive,
                _try_salvage_completed_orphan_target,
                dispatch_store_dir,
                list_dispatch_jobs,
                load_dispatch_job,
            )

            for job in list_dispatch_jobs(target_session_id=sid):
                if job.status not in ("pending", "running"):
                    continue
                if _is_watcher_alive(job):
                    continue
                job_path = dispatch_store_dir() / f"{job.job_id}.json"
                with locked_file(job_path, timeout_s=1.0):
                    disk_job = load_dispatch_job(job_path)
                    if disk_job is None or disk_job.status not in ("pending", "running"):
                        continue
                    if _try_salvage_completed_orphan_target(disk_job, now_ts=now):
                        changed = True
                        if disk_job.caller_session_id:
                            with contextlib.suppress(Exception):
                                callback_inbox_dispatcher.try_deliver_callback_inbox(
                                    disk_job.caller_session_id
                                )

        # 2) 若本体仍停留在 running/queued，则收敛至 completed
        with contextlib.suppress(Exception):
            from frago.session.service import get_default_session_service

            svc = get_default_session_service()
            rec = svc.get_session(sid)
            if rec is not None and (getattr(rec, "lifecycle_state", "") or "").lower() in (
                "running",
                "queued",
            ):
                svc.reconcile_session_lifecycle(
                    sid,
                    agent_kernel_id=harness.kernel,
                    is_alive=False,
                    observed_terminal_state="completed",
                    now_ts=now,
                    persist=True,
                )
                changed = True

        if changed:
            return {
                "harness": harness.name,
                "session_id": sid,
                "status": "completed_zombie_reconciled",
            }
        return None

    def _evaluate_and_handle_wedged_backstop(
        self,
        harness: TmuxHarnessMeta,
        *,
        now: float,
        cfg: Any,
        completion_done: bool,
        idle_verdict: HarnessIdleVerdict | None,
        unchanged_scans: int,
        first_hash_ts: float,
    ) -> dict[str, Any] | None:
        """类型 3（选项 A）：四重守卫成立时，保全 tmux 现场 + 写本体 error + 去重告警 + 解锁队列不重放。"""
        if harness.attached_clients > 0 or not harness.name.startswith(_PREFIX):
            return None
        if completion_done or harness.pane_command.lower() in _SHELL_NAMES:
            return None

        wedged_grace_secs = float(getattr(cfg, "wedged_grace_secs", 1800))
        min_unchanged_scans = int(getattr(cfg, "wedged_min_unchanged_scans", 3))
        blocking_prompt = _detect_blocking_tui_prompt(harness.pane_text)
        if blocking_prompt:
            raw_fast = getattr(
                cfg,
                "wedged_blocking_prompt_grace_secs",
                _DEFAULT_BLOCKING_PROMPT_GRACE_SECS,
            )
            fast_grace = (
                float(raw_fast)
                if isinstance(raw_fast, (int, float)) and not isinstance(raw_fast, bool)
                else _DEFAULT_BLOCKING_PROMPT_GRACE_SECS
            )
            effective_grace_secs = min(fast_grace, wedged_grace_secs)
            effective_min_scans = min(min_unchanged_scans, 3)
        else:
            effective_grace_secs = wedged_grace_secs
            effective_min_scans = min_unchanged_scans

        last_active_ts = self._compute_latest_activity_anchor(harness)
        silent_age = max(0.0, now - last_active_ts)
        hash_stable_age = max(0.0, now - first_hash_ts)
        if (
            silent_age < effective_grace_secs
            or unchanged_scans < effective_min_scans
            or hash_stable_age < effective_grace_secs
        ):
            return None

        # 类型 2（100% 豁免）：存在任何活跃 OS 子进程、子 shell 或存活派发 watcher
        if self._has_active_child_processes(harness):
            return None
        if idle_verdict is not None and idle_verdict.has_running_subshells:
            return None
        if self._has_alive_dispatch_watcher(harness.session_id):
            return None

        sid = harness.session_id
        from frago.server.services import session_watchdog

        repeat_after_s = float(getattr(session_watchdog, "REPEAT_AFTER_S", 3600.0))
        already_reconciled = harness.name in self._wedged_reconciled
        due_for_alert = (now - self._wedged_alerted_at.get(sid, 0.0)) >= repeat_after_s
        if already_reconciled and not due_for_alert:
            return {
                "harness": harness.name,
                "session_id": sid,
                "status": "wedged_preserved_already_reconciled",
            }

        preserved_tmux_name = harness.name
        if not already_reconciled:
            # 1) 严禁 kill-session / reclaim_harness：
            #    先将卡死 tmux 会话重命名为取证名（frago-wedged-<sid>-<ts>）完整保全现场供人工排查，
            #    并从热池槽位摘除旧句柄，使下游 acquire() 沿 --resume 拉起全新的继承会话。
            pooled = self._find_pooled_session(sid)
            if pooled is not None and getattr(pooled, "status", None) in ("busy", "timed_out"):
                with contextlib.suppress(Exception):
                    pooled.status = "idle"
            preserved_tmux_name = self._preserve_wedged_tmux_scene(harness, now=now)
            self._detach_pooled_session(sid)

            # 2) 通过本体受控写路径落盘 error，复用 workbench 既有会话错误提示通道
            prompt_note = f"、命中阻塞提示 {blocking_prompt}" if blocking_prompt else ""
            diag = (
                f"检测到会话卡死（静默 {int(silent_age)}s、窗格连续 {unchanged_scans} 轮无变化"
                f"{prompt_note}且无活跃子进程）；已保全 tmux 现场 {preserved_tmux_name}（原 {harness.name}）并解锁后续队列（不重放卡死指令）"
            )
            with contextlib.suppress(Exception):
                from frago.session.service import get_default_session_service

                get_default_session_service().reconcile_session_lifecycle(
                    sid,
                    agent_kernel_id=harness.kernel,
                    is_alive=False,
                    observed_error=diag,
                    now_ts=now,
                    persist=True,
                )

            # 3) 清理死锁遗留的注入锁，绝不把卡死指令放回队列重放
            with contextlib.suppress(Exception):
                from frago.server.services import workbench_queue

                workbench_queue.clear_wedged_inject_state(sid)

            # 4) 将已无存活 watcher 的卡滞异步派发单按周期回收契约收口为 failed
            reaped_callers: set[str] = set()
            with contextlib.suppress(Exception):
                from frago.file_guard import locked_file
                from frago.session.async_dispatch import (
                    CALLBACK_LEGITIMATE_WAIT_DISPOSITIONS,
                    CALLBACK_ORPHAN_RUNNING_GRACE_S,
                    _is_watcher_alive,
                    _parse_utc_ts,
                    dispatch_store_dir,
                    list_dispatch_jobs,
                    load_dispatch_job,
                    reap_orphan_dispatch_job,
                )

                for job in list_dispatch_jobs(target_session_id=sid):
                    if job.status not in ("pending", "running"):
                        continue
                    if _is_watcher_alive(job):
                        continue
                    job_path = dispatch_store_dir() / f"{job.job_id}.json"
                    with locked_file(job_path, timeout_s=1.0):
                        disk_job = load_dispatch_job(job_path)
                        if disk_job is None:
                            continue
                        cur_status = (disk_job.status or "").strip().lower()
                        cur_ds = (getattr(disk_job, "delivery_state", "queued") or "queued").strip().lower()
                        cur_wd = getattr(disk_job, "wait_disposition", None)
                        if cur_status not in ("pending", "running"):
                            continue
                        if cur_wd in CALLBACK_LEGITIMATE_WAIT_DISPOSITIONS:
                            continue
                        updated_ts = (
                            _parse_utc_ts(disk_job.updated_at)
                            or _parse_utc_ts(disk_job.created_at)
                            or now
                        )
                        created_ts = _parse_utc_ts(disk_job.created_at) or updated_ts
                        elapsed_update = max(0.0, now - updated_ts)
                        elapsed_create = max(0.0, now - created_ts)
                        if (
                            elapsed_update >= CALLBACK_ORPHAN_RUNNING_GRACE_S
                            and elapsed_create >= CALLBACK_ORPHAN_RUNNING_GRACE_S
                        ):
                            reap_orphan_dispatch_job(
                                disk_job.job_id,
                                reap_reason="orphan_watcher_dead",
                                reap_trigger="periodic_reconcile",
                                prior_job_status=cur_status,
                                prior_delivery_state=cur_ds,
                                prior_wait_disposition=cur_wd,
                                watcher_alive=False,
                                target_session_alive=False,
                                elapsed_since_update_s=elapsed_update,
                                elapsed_since_create_s=elapsed_create,
                                grace_s=CALLBACK_ORPHAN_RUNNING_GRACE_S,
                            )
                            caller_sid = (disk_job.caller_session_id or "").strip()
                            if caller_sid:
                                reaped_callers.add(caller_sid)

            # 5) 触发后续排队消息与待投 CallbackInbox 投递
            with contextlib.suppress(Exception):
                from frago.server.services import workbench_queue

                if workbench_queue.list_queue(sid):
                    workbench_queue.try_auto_inject(sid)

            with contextlib.suppress(Exception):
                from frago.server.services import callback_inbox_dispatcher

                callback_inbox_dispatcher.try_deliver_callback_inbox(sid)
                for caller_sid in reaped_callers:
                    if caller_sid != sid:
                        callback_inbox_dispatcher.try_deliver_callback_inbox(caller_sid)

            if preserved_tmux_name == harness.name:
                self._wedged_reconciled.add(harness.name)
            else:
                self._pane_hash_tracker.pop(harness.name, None)

        if due_for_alert:
            with contextlib.suppress(Exception):
                session_watchdog._notify(
                    f"会话卡死告警（已保全现场）\n"
                    f"会话：{sid}\n"
                    f"Tmux：{preserved_tmux_name}\n"
                    f"静默：{int(silent_age)}s（连续 {unchanged_scans} 轮无输出且无活跃子进程）"
                )
            self._wedged_alerted_at[sid] = now

        out: dict[str, Any] = {
            "harness": harness.name,
            "forensic_tmux": preserved_tmux_name,
            "session_id": sid,
            "status": "wedged_backstop_option_a",
        }
        if blocking_prompt:
            out["blocking_prompt"] = blocking_prompt
            out["grace_secs"] = effective_grace_secs
        return out

    def _is_coreagent_runner_busy(self, session_id: str) -> bool:
        """检查常驻 coreagent_runner 是否正忙或仍有排队待跑轮次。"""
        if not session_id or not session_id.startswith("core_"):
            return False
        try:
            from frago.server.services import coreagent_runner

            return bool(
                coreagent_runner.busy(session_id)
                or coreagent_runner.queued_count(session_id) > 0
            )
        except Exception as exc:
            logger.debug("检查 coreagent_runner 忙碌状态失败 session_id=%s: %s", session_id, exc)
            return False

    def _get_coreagent_runner_touched_at(self, session_id: str) -> float | None:
        """从常驻 coreagent_runner 提取最近一次投喂或完结时刻戳。"""
        if not session_id or not session_id.startswith("core_"):
            return None
        try:
            from frago.server.services import coreagent_runner

            return coreagent_runner.last_touched_at(session_id)
        except Exception as exc:
            logger.debug("读取 coreagent_runner touched_at 失败 session_id=%s: %s", session_id, exc)
            return None

    def _find_pooled_session(self, session_id: str) -> Any | None:
        try:
            from frago.server.services.ui_session_runner import get_runner

            runner = get_runner()
            return runner._pool.peek(session_id)
        except (ImportError, AttributeError) as exc:
            logger.debug("查找常驻会话失败 session_id=%s: %s", session_id, exc)
            return None

    def _detach_pooled_session(self, session_id: str) -> bool:
        """从 UI 常驻池摘除会话句柄及别名，不 kill tmux 进程。"""
        try:
            from frago.server.services.ui_session_runner import get_runner

            runner = get_runner()
            detach_fn = getattr(runner, "detach", None)
            if callable(detach_fn):
                return bool(detach_fn(session_id))
            pool = getattr(runner, "_pool", None)
            pool_detach = getattr(pool, "detach", None)
            if callable(pool_detach):
                return pool_detach(session_id) is not None
        except (ImportError, AttributeError) as exc:
            logger.debug("摘除常驻会话句柄失败 session_id=%s: %s", session_id, exc)
        return False

    def _preserve_wedged_tmux_scene(self, harness: TmuxHarnessMeta, *, now: float) -> str:
        """将卡死 tmux 会话重命名为取证名 ``frago-wedged-<sid>-<ts>``，绝不 ``kill-session``。"""
        if harness.is_borrowed or not harness.name.startswith(_PREFIX):
            return harness.name
        exists, _ = _run_tmux_checked("has-session", "-t", harness.name)
        if not exists:
            return harness.name
        base = f"frago-wedged-{harness.session_id}-{int(now)}"
        candidates = [base, *(f"{base}-{idx}" for idx in range(1, 10))]
        for candidate in candidates:
            occupied, _ = _run_tmux_checked("has-session", "-t", candidate)
            if occupied:
                continue
            renamed, _ = _run_tmux_checked("rename-session", "-t", harness.name, candidate)
            if renamed:
                logger.info(
                    "选项 A 已将卡死 tmux 会话重命名为取证现场：%s -> %s（session_id=%s）",
                    harness.name,
                    candidate,
                    harness.session_id,
                )
                return candidate
        return harness.name

    _WEDGED_PREFIX = "frago-wedged-"
    _WEDGED_TS_RE = re.compile(r"-(\d{9,11})(?:-\d+)?$")

    @classmethod
    def _parse_wedged_forensic_name(cls, name: str) -> tuple[str | None, float | None]:
        """从 ``frago-wedged-<session_id>-<ts>[-<idx>]`` 解析会话 ID 与保全时间戳。"""
        if not name.startswith(cls._WEDGED_PREFIX):
            return None, None
        rest = name[len(cls._WEDGED_PREFIX) :]
        m = cls._WEDGED_TS_RE.search(rest)
        if not m:
            return (rest or None), None
        sid = rest[: m.start()] or None
        try:
            ts = float(m.group(1))
        except ValueError:
            ts = None
        return sid, ts

    @staticmethod
    def _evaluate_recovered_after_wedged(
        session_id: str | None,
        wedged_ts: float,
    ) -> dict[str, Any]:
        """对照本体状态判定该保全现场对应的会话是否在保全之后已续跑完工。"""
        if not session_id:
            return {"recovered_after_wedged": False}
        try:
            from frago.session.service import _parse_iso_epoch, get_default_session_service

            rec = get_default_session_service().get_session(session_id)
            if rec is None:
                return {"recovered_after_wedged": False}
            lc = str(getattr(rec, "lifecycle_state", "") or "").strip().lower()
            raw_upd = getattr(rec, "updated_at", None)
            if isinstance(raw_upd, (int, float)) and not isinstance(raw_upd, bool):
                upd_ts: float | None = float(raw_upd)
            else:
                upd_ts = _parse_iso_epoch(raw_upd)
            recovered = bool(lc == "completed" and upd_ts is not None and upd_ts > wedged_ts)
            info: dict[str, Any] = {
                "recovered_after_wedged": recovered,
                "ontology_lifecycle_state": lc or None,
            }
            if upd_ts is not None:
                info["ontology_updated_at"] = upd_ts
            return info
        except Exception as exc:  # noqa: BLE001
            logger.debug("核对保全现场本体恢复态失败 session_id=%s: %s", session_id, exc)
            return {"recovered_after_wedged": False}

    def inspect_wedged_forensic_sessions(
        self, *, now: float | None = None
    ) -> list[dict[str, Any]]:
        """只读巡检现存 ``frago-wedged-*`` 取证现场，并对照本体状态标明 ``recovered_after_wedged``。"""
        now_ts = time.time() if now is None else float(now)
        lines = _run_tmux(
            "list-sessions",
            "-F",
            "#{session_name} #{session_created} #{session_attached}",
        ).splitlines()
        inspected: list[dict[str, Any]] = []
        for line in lines:
            parts = line.strip().split()
            if len(parts) < 3:
                continue
            name, created_str, attached_str = parts[0], parts[1], parts[2]
            if not name.startswith(self._WEDGED_PREFIX):
                continue
            try:
                attached_count = int(attached_str)
            except ValueError:
                attached_count = 0
            sid, wedged_ts = self._parse_wedged_forensic_name(name)
            if wedged_ts is None:
                try:
                    wedged_ts = float(created_str)
                except ValueError:
                    continue
            recovery_meta = self._evaluate_recovered_after_wedged(sid, wedged_ts)
            inspected.append(
                {
                    "harness": name,
                    "session_id": sid,
                    "wedged_ts": int(wedged_ts),
                    "age_secs": max(0, int(now_ts - wedged_ts)),
                    "attached_clients": attached_count,
                    "status": (
                        "recovered_after_wedged"
                        if recovery_meta.get("recovered_after_wedged")
                        else "wedged_forensic_preserved"
                    ),
                    **recovery_meta,
                }
            )
        return inspected

    def _reap_expired_wedged_forensic_sessions(
        self, *, now: float, ttl_secs: float
    ) -> list[dict[str, Any]]:
        """清理超期且无人附着的 ``frago-wedged-*`` 取证现场，防止长期堆积耗尽资源。"""
        if ttl_secs <= 0:
            return []
        lines = _run_tmux(
            "list-sessions",
            "-F",
            "#{session_name} #{session_created} #{session_attached}",
        ).splitlines()
        reaped: list[dict[str, Any]] = []
        for line in lines:
            parts = line.strip().split()
            if len(parts) < 3:
                continue
            name, created_str, attached_str = parts[0], parts[1], parts[2]
            if not name.startswith(self._WEDGED_PREFIX):
                continue
            try:
                attached_count = int(attached_str)
            except ValueError:
                attached_count = 0
            if attached_count > 0:
                continue

            sid, wedged_ts = self._parse_wedged_forensic_name(name)
            if wedged_ts is None:
                try:
                    wedged_ts = float(created_str)
                except ValueError:
                    continue

            age = now - wedged_ts
            if age < ttl_secs:
                continue
            recovery_meta = self._evaluate_recovered_after_wedged(sid, wedged_ts)
            killed, _ = _run_tmux_checked("kill-session", "-t", name)
            if killed:
                logger.info(
                    "已清理超期卡死取证现场 %s（age=%.0fs >= ttl=%.0fs, recovered_after_wedged=%s）",
                    name,
                    age,
                    ttl_secs,
                    recovery_meta.get("recovered_after_wedged", False),
                )
                reaped.append(
                    {
                        "harness": name,
                        "session_id": sid,
                        "status": "wedged_forensic_expired_reaped",
                        "age_secs": int(age),
                        **recovery_meta,
                    }
                )
        return reaped

    def _is_async_dispatch_active(self, session_id: str) -> bool:
        """检查会话作为 caller 或 target 是否有未决未送达的异步派发任务。"""
        if not session_id:
            return False
        _terminal_statuses = ("completed", "failed", "cancelled", "superseded")
        try:
            from frago.session.async_dispatch import list_dispatch_jobs

            # 作为目标正在被派发执行的
            target_jobs = list_dispatch_jobs(target_session_id=session_id)
            for j in target_jobs:
                if j.status in _terminal_statuses:
                    continue
                if j.status in ("pending", "running", "delivering"):
                    return True
                if getattr(j, "delivery_state", None) in ("queued", "delivering"):
                    return True

            # 作为调用方正在等待异步回传唤醒的
            caller_jobs = list_dispatch_jobs(caller_session_id=session_id)
            for j in caller_jobs:
                if j.status in _terminal_statuses:
                    continue
                if j.status in ("pending", "running", "delivering"):
                    return True
                if getattr(j, "delivery_state", None) in ("queued", "delivering"):
                    return True
        except Exception as e:
            logger.debug("Failed checking async dispatch jobs: %s", e)
        return False

    def _has_pending_workbench_queue(self, session_id: str) -> bool:
        """检查会话工作台队列是否有尚未弹出的待注入消息。"""
        if not session_id:
            return False
        try:
            from frago.server.services import workbench_queue as wq

            read_idx = getattr(wq, "_read_active_queues_index", None)
            if callable(read_idx) and session_id in read_idx():
                return True
            items = wq.list_queue(session_id)
            return len(items) > 0
        except Exception:
            return False

    def _get_latest_dispatch_completion_ts(self, session_id: str) -> float | None:
        """从 async_dispatch 任务账本提取最后一次已送达完成的时刻戳。"""
        try:
            from frago.session.async_dispatch import list_dispatch_jobs

            jobs = list_dispatch_jobs(target_session_id=session_id)
            if not jobs:
                return None
            completed_jobs = [
                j for j in jobs if j.status == "completed" and j.completed_at
            ]
            if not completed_jobs:
                return None
            latest = max(completed_jobs, key=lambda j: j.completed_at or "")
            if latest.completed_at:
                # 兼容 ISO 格式解析
                dt = datetime.fromisoformat(latest.completed_at.replace("Z", "+00:00"))
                return dt.timestamp()
        except Exception:
            pass
        return None

    def _resolve_timeout_threshold(
        self,
        session_id: str,
        *,
        default_timeout: float,
        worker_timeout: float,
        harness: TmuxHarnessMeta | None = None,
    ) -> float:
        """判定会话应套用一次性后台 Worker 冷却门槛还是默认长闲置门槛。"""
        try:
            from frago.session.async_dispatch import list_dispatch_jobs

            jobs = list_dispatch_jobs(target_session_id=session_id)
            if jobs:
                latest = max(jobs, key=lambda j: j.updated_at)
                # 仅对单轮一次性 worker 且已成功送达的会话应用更快的 worker_timeout；
                # 若该会话后来已被人工在工作台唤醒（热池/coreagent_runner 在跑，或有派发完结后的新写入/新进程），
                # 应升级为普通工作台长闲置门槛（default_timeout）。
                if (
                    latest.kind == "worker"
                    and latest.mode in ("new", "worker")
                    and latest.delivery_state == "delivered"
                ):
                    if self._find_pooled_session(session_id) is not None:
                        return default_timeout
                    if self._get_coreagent_runner_touched_at(session_id) is not None:
                        return default_timeout

                    dispatch_ts: float | None = None
                    raw_ts = getattr(latest, "completed_at", None) or getattr(latest, "updated_at", None)
                    if isinstance(raw_ts, str) and raw_ts:
                        with contextlib.suppress(ValueError):
                            dispatch_ts = datetime.fromisoformat(
                                raw_ts.replace("Z", "+00:00")
                            ).timestamp()

                    if dispatch_ts is not None:
                        if harness is not None and harness.created_epoch_secs > dispatch_ts + 5.0:
                            return default_timeout
                        kernel = (
                            harness.kernel
                            if harness is not None
                            else ("coreagent" if session_id.startswith("core_") else "claude")
                        )
                        transcript_ts = self._get_transcript_mtime(session_id, kernel)
                        if transcript_ts is not None and transcript_ts > dispatch_ts + 5.0:
                            return default_timeout

                    return worker_timeout
        except Exception:
            pass
        return default_timeout

    def _get_transcript_mtime(self, session_id: str, kernel: str) -> float | None:
        """获取转录文件的最终修改时间戳。"""
        try:
            adapter = get_kernel_session_adapter(kernel)
            path = adapter.locate_transcript(session_id)
            if path is not None and path.is_file():
                return path.stat().st_mtime
        except Exception:
            pass
        return None

    def _quit_borrowed_harness(self, harness: TmuxHarnessMeta) -> None:
        """向借住模式宿主窗口投喂退出序列，退回 shell，不杀 session。"""
        try:
            adapter = get_kernel_session_adapter(harness.kernel)
            keys = adapter.safe_terminate_command(harness.session_id, is_borrowed=True)
            if not keys:
                keys = ["C-c", "C-c", "exit", "C-d"]
            for k in keys:
                _run_tmux("send-keys", "-t", harness.name, k)
                time.sleep(0.1)
        except Exception as e:
            logger.debug("Failed sending quit keys to borrowed harness %s: %s", harness.name, e)
