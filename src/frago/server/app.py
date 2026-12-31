"""FastAPI application factory for Frago Web Service.

Creates and configures the FastAPI application with:
- CORS middleware for local development
- Static file serving for frontend assets
- API routers for all endpoints
- WebSocket endpoint for real-time updates
- Background session synchronization
"""

import asyncio
import os
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from frago.server.routes import (
    agent_router,
    app_pages_router,
    browser_dashboard_router,
    config_router,
    data_repo_router,
    files_router,
    github_star_router,
    guide_router,
    init_router,
    recipes_router,
    settings_router,
    skills_router,
    system_router,
    viewer_router,
    workspace_router,
)
from frago.server.services.community_recipe_service import CommunityRecipeService
from frago.server.services.scheduler_service import SchedulerService
from frago.server.services.version_service import VersionCheckService
from frago.server.state import StateManager
from frago.server.websocket import MessageType, create_message, manager


def _wire_timeline_broadcast(register_hook) -> None:
    """Install hook that bridges new trace_entry writes → WS timeline_event.

    The hook humanizes the raw timeline entry into the same TimelineEvent
    shape the frontend (useTimeline.ts) already consumes. Legacy PA event
    types are skipped here because `PrimaryAgentService._broadcast_pa_event`
    already emits them on the same WS channel — double-broadcasting would
    cause duplicate renders (entries have different ids).
    """
    import asyncio

    # Types already broadcast by PrimaryAgentService._broadcast_pa_event
    _LEGACY_BROADCAST_TYPES = frozenset({
        "pa_ingestion", "pa_decision",
        "pa_agent_launched", "pa_agent_exited", "pa_reply",
    })

    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None

    def _build_frontend_event(entry: dict) -> dict | None:
        """Humanize a raw timeline entry into the TimelineEvent shape.

        Returns None if this entry is already covered by the legacy PA broadcast
        path (to avoid duplicates).
        """
        data = entry.get("data") or {}
        legacy_event_type = data.get("event_type")
        if legacy_event_type in _LEGACY_BROADCAST_TYPES:
            return None

        from frago.server.services.timeline_service import humanize_event

        # For entries with data_type alone (no legacy event_type), synthesize
        # a reasonable title/subtitle from data_type + event + subkind
        if legacy_event_type:
            humanized = humanize_event(legacy_event_type, data)
            title = humanized["title"]
            subtitle = humanized["subtitle"]
            event_type = humanized["event_type"]
        else:
            data_type = entry.get("data_type", "event")
            subkind = entry.get("subkind", "")
            event = entry.get("event")
            title = event or f"{subkind}/{data_type}" if subkind else data_type
            subtitle = None
            # Surface reflection/os_event/task_state substatus
            if data_type == "task_state":
                status = data.get("status")
                prev = data.get("prev_status")
                if status and prev:
                    subtitle = f"{prev} → {status}"
                elif status:
                    subtitle = f"status={status}"
            elif data_type == "os_event":
                subtitle = data.get("title") or data.get("os_event_type")
            elif data_type == "thought":
                subtitle = data.get("prompt_hint") or data.get("trigger")
            event_type = data_type

        return {
            "id": entry.get("id", ""),
            "timestamp": entry.get("ts", ""),
            "event_type": event_type,
            "title": title,
            "subtitle": subtitle,
            "task_id": entry.get("task_id"),
            "msg_id": entry.get("msg_id"),
            "run_id": data.get("run_id"),
            "raw_data": {
                "thread_id": entry.get("thread_id"),
                "parent_id": entry.get("parent_id"),
                "origin": entry.get("origin"),
                "subkind": entry.get("subkind"),
                "data_type": entry.get("data_type"),
                **data,
            },
        }

    def _broadcast(entry_dict: dict) -> None:
        frontend_event = _build_frontend_event(entry_dict)
        if frontend_event is None:
            return   # covered by legacy PA broadcast path

        msg = {
            "type": MessageType.TIMELINE_EVENT,
            "timestamp": frontend_event["timestamp"],
            "data": frontend_event,
            "event": frontend_event,
        }
        coro = manager.broadcast(msg)
        if loop is not None:
            try:
                asyncio.run_coroutine_threadsafe(coro, loop)
                return
            except RuntimeError:
                pass
        try:
            cur_loop = asyncio.get_event_loop()
            cur_loop.create_task(coro)
        except RuntimeError:
            pass

    register_hook(_broadcast)


@asynccontextmanager
async def lifespan(app: FastAPI):  # noqa: ARG001
    """Application lifespan manager.

    Handles startup and shutdown events:
    - Initialize cache with preloaded data
    - Auto-sync official resources if enabled
    - Start background session sync
    - Start community recipe refresh service
    - Stop services on shutdown
    """
    import logging

    logger = logging.getLogger(__name__)

    # Lay down packaged knowledge the user is meant to edit — the book topics,
    # the constitution, the hook rules and prompts — before anything reads them.
    # After an upgrade the package's copy replaces the one on disk; a copy the
    # user edited is backed up beside it first (see user_resource_seed). Runs
    # first because the review pass and the book command both read what it puts
    # there.
    try:
        from frago.init.user_resource_seed import seed_user_resources

        logger.info("user resources: %s", seed_user_resources().summary())
    except Exception as e:
        logger.warning("Failed to seed user resources: %s", e)

    try:
        from frago.employee.builtin_posts import seed_builtin_employees

        logger.info("builtin employees: %s", seed_builtin_employees().summary())
    except Exception as e:
        logger.warning("Failed to seed builtin employees: %s", e)

    # Startup: Initialize state manager (unified state)
    state_manager = StateManager.get_instance()
    await state_manager.initialize()

    # Phase 3 (去账本): board EXECUTING-task zombie cleanup 已退役——sub-agent worker
    # 由 `frago agent start` 常驻会话承载，不再有 board run-type task 状态机要回收。

    # Auto-sync official resources if enabled
    try:
        from frago.init.config_manager import load_config
        from frago.server.services.official_resource_sync_service import (
            OfficialResourceSyncService,
        )

        config = load_config()
        if config.official_resource_sync_enabled:
            logger.info("Auto-syncing official resources from GitHub...")
            OfficialResourceSyncService.start_sync()
    except Exception as e:
        logger.warning("Failed to auto-sync official resources: %s", e)

    # SyncService 120s 全盘 5 内核镜像轮询已停用：coreagent/agy 原生目录直搜去重，
    # 历史 ~/.frago/sessions/ 冷档案仅作兼容只读源；需同步时由 `frago session sync`
    # 或单场终态增量归档显式调用 SyncService.sync_now / sync_incremental。

    # Start community recipe service (60s refresh interval). Nothing here waits
    # on GitHub: startup used to fetch the community list before serving its
    # first request, so a slow — or rate-limited, which is the normal state for
    # an unauthenticated gh — api.github.com held the whole server shut. The
    # list arrives over the websocket a moment later instead.
    community_service = CommunityRecipeService.get_instance()
    await community_service.start()

    # Same for the PyPI update check: publish the installed version now, let
    # the background loop discover whether a newer one exists.
    version_service = VersionCheckService.get_instance()
    version_service.prime()
    await version_service.start()

    # Prepare recipe scheduler (started after PA wiring below)
    scheduler = SchedulerService.get_instance()

    # Start tab cleanup service (periodic orphan tab reconciliation)
    from frago.server.services.tab_cleanup_service import TabCleanupService

    tab_cleanup = TabCleanupService.get_instance()
    await tab_cleanup.start()

    # Start host resource boundary 5s pressure monitor (phys_footprint + L0-L3 hysteresis + CfT sleep)
    from frago.resource_boundary.pressure_monitor import HostResourceMonitorService
    from frago.server.services.dispatch_runtime_service import AsyncDispatchRuntimeService

    resource_monitor = HostResourceMonitorService.get_instance()
    await resource_monitor.start()

    # Phase 2: host all async_dispatch lifecycles in the single server event loop (0 watcher subprocesses)
    dispatch_runtime = AsyncDispatchRuntimeService.get_instance()
    await dispatch_runtime.start()
    resource_monitor.register_tick_hook(
        lambda _res: dispatch_runtime.drain_queued_dispatches()
    )
    resource_monitor.register_tick_hook(
        lambda _res: scheduler.drain_queued_schedules()
    )

    # Start WebUI session idle-reclaim service (periodic eviction of idle tmux
    # claude sessions driven from the claude-sessions page).
    from frago.server.services.ui_session_lifecycle import UiSessionLifecycleService

    ui_session_lifecycle = UiSessionLifecycleService.get_instance()
    await ui_session_lifecycle.start()

    # Keep the virtual desktop up whenever a person wants it there. Deliberately
    # not a DaemonService entry: that one restarts on any non-zero exit, which
    # would resurrect a desktop the operator just shut down.
    from frago.server.services.virtual_os_lifecycle import VirtualOsLifecycleService

    virtual_os = VirtualOsLifecycleService.get_instance()
    await virtual_os.start()

    # Start Claude Code subscription usage probe (10-minute cadence). Only this
    # machine can answer "how much of the week is gone" — there is no API for it,
    # the local claude binary is the source. Absent binary just means the rail
    # bottom has nothing to draw.
    from frago.server.services.claude_usage_service import ClaudeUsageService

    claude_usage = ClaudeUsageService.get_instance()
    await claude_usage.start()

    # Start hourly orphan recipe reaper (kills recipe daemon leftovers that no
    # supervisor owns any more — e.g. a HUD surviving a SIGKILLed server).
    from frago.server.services.orphan_recipe_cleanup_service import (
        OrphanRecipeCleanupService,
    )

    orphan_cleanup = OrphanRecipeCleanupService.get_instance()
    await orphan_cleanup.start()

    # Mirror every agent's installed skills into ~/.frago/skills on a timer, so
    # the session page's "/" menu lists what claude / codex / opencode have.
    from frago.server.services.skill_service import SkillSyncService

    skill_sync = SkillSyncService.get_instance()
    await skill_sync.start()

    # Start the vibe teaming sync loop. Both sides' agents are only awake while
    # somebody is talking to them, so something that stays awake has to fetch
    # the peer's messages and feed them in. Idles without touching the network
    # when this machine is in no team, which is the normal state.
    from frago.server.services.team_sync_service import TeamSyncService
    from frago.server.services.whisper_sync_service import WhisperSyncService

    team_sync = TeamSyncService.get_instance()
    await team_sync.start()

    whisper_sync = WhisperSyncService.get_instance()
    await whisper_sync.start()

    # Start autonomous workbench queue patrol (decouples callback delivery from WebUI views)
    from frago.server.services import workbench_queue
    from frago.server.services.workbench_queue_patrol_service import (
        WorkbenchQueuePatrolService,
    )

    workbench_queue.mark_server_process(True)
    # Top-3: 登记宿主机冷重启台账（冷重启自动激活 90s 预热门控，常规 8093 重启仅 5s 缓冲）
    try:
        from frago.server.websocket import get_server_boot_id
        from frago.session.boot_ledger import record_server_boot_and_detect_cold_reboot

        await asyncio.to_thread(
            record_server_boot_and_detect_cold_reboot,
            server_boot_id=get_server_boot_id(),
        )
    except Exception:
        logger.debug("Failed to record server boot ledger", exc_info=True)
    # 启动时先做一次可恢复回调对账与全量回调/孤儿对账，自愈索引并接管跨重启派单
    try:
        from frago.session.async_dispatch import (
            reconcile_callback_ledger_and_orphans,
            reconcile_recoverable_callback_deliveries,
        )

        await asyncio.to_thread(reconcile_recoverable_callback_deliveries)
        await asyncio.to_thread(
            reconcile_callback_ledger_and_orphans,
            trigger="startup_reconcile",
        )
    except Exception:
        logger.debug("Initial recoverable callback reconciliation failed", exc_info=True)
    queue_patrol = WorkbenchQueuePatrolService.get_instance()
    await queue_patrol.start()

    # Deploy frago-core binary if missing or outdated, then sync event registration
    try:
        from frago.init.hook_binary import deploy_hook_binary, sync_hook_events
        from frago.init.retired_artifacts import retire_superseded_install_artifacts

        hook_path = deploy_hook_binary()

        # Collect what older frago versions left inside ~/.claude/ — hook
        # scripts, slash commands, skills. Nothing else ever will: a machine
        # installed in March keeps running March's copies until something on
        # that machine removes them, and the server is the only part of frago
        # that runs everywhere without being asked. After the deploy, not
        # before: deploy is what clears the stale frago-hook binary out of the
        # same legacy directory, and the sweep can only retire the empty
        # directory once that is gone.
        retired = retire_superseded_install_artifacts()
        if retired:
            logger.info("Retired superseded install artifacts: %s", ", ".join(retired))
        logger.info("Hook binary ready: %s", hook_path)
        sync_hook_events(str(hook_path))

        # agy 读的是另一份文件、另一套方言（~/.gemini/config/hooks.json + agy-hook 垫片）。
        # 单独一步：它失败不该把 claude 那份已经成功的登记也拖没。
        from frago.init.hook_binary import sync_agy_hook_events

        sync_agy_hook_events()
    except Exception as e:
        logger.warning("Failed to deploy hook binary: %s", e)

    # Bridge the same hook binary into opencode, when opencode is installed
    try:
        from frago.init.opencode_plugin import deploy_opencode_plugin
        plugin_path = deploy_opencode_plugin()
        if plugin_path:
            logger.info("opencode plugin ready: %s", plugin_path)
    except Exception as e:
        logger.warning("Failed to deploy opencode plugin: %s", e)

    # Register the same hook binary with codex, when codex is installed. codex
    # speaks the Claude Code hook protocol natively, so this is a registration
    # file and no bridge process.
    try:
        from frago.init.codex_hooks import TRUST_HINT, sync_codex_hook_events
        from frago.init.hook_binary import get_engine_argv, get_hook_binary_path

        codex_hooks_path = sync_codex_hook_events(
            " ".join([get_hook_binary_path(), *get_engine_argv()])
        )
        if codex_hooks_path:
            logger.info("codex hooks registered: %s — %s", codex_hooks_path, TRUST_HINT)
    except Exception as e:
        logger.warning("Failed to register codex hooks: %s", e)

    # Ensure CfT wrapper (if installed) and default CfT extension profile
    # (vertical_tabs, developer_mode, NativeMessagingHosts) are initialized on
    # every install / upgrade without touching active locked profiles or network.
    try:
        from frago.browser.extension.lifecycle import ensure_cft_default_setup

        cft_setup = ensure_cft_default_setup(fetch_if_missing=False, ensure_daemon=False)
        logger.info(
            "CfT default environment ready: profile=%s wrapper_updated=%s",
            cft_setup.get("profile_dir"),
            cft_setup.get("wrapper_updated"),
        )
    except Exception as e:
        logger.warning("Failed to initialize CfT default environment: %s", e)

    # Cleanup old trace files & orphan recipe/outbox isolated temp dirs
    from frago.telemetry.trace import cleanup_old_traces, register_broadcast_hook
    cleanup_old_traces()
    try:
        from frago.recipes import attachment_security, isolation

        isolation.cleanup_orphan_run_tmpdirs()
        attachment_security.cleanup_orphan_staging_dirs()
    except Exception:
        logger.debug("Orphan recipe/outbox temp dir cleanup failed", exc_info=True)

    # Wire timeline entries → WS timeline_event (spec 20260418-timeline-consumer-unification Phase 3)
    _wire_timeline_broadcast(register_broadcast_hook)

    # Initialize Primary Agent (PID 1 — always available, independent of features)
    from frago.server.services.primary_agent_service import PrimaryAgentService

    primary_agent = PrimaryAgentService.get_instance()
    try:
        await primary_agent.initialize()
    except Exception as e:
        logger.warning("Failed to initialize Primary Agent: %s", e)

    # Start task ingestion scheduler (if enabled in config)
    ingestion_scheduler = await _start_ingestion_scheduler(logger)

    # Start daemon service (supervises config-declared recipe daemons, if enabled)
    daemon_service = await _start_daemon_service(logger)

    # Telemetry: ensure config exists + report server start for DAU tracking
    try:
        from frago.telemetry import capture
        from frago.telemetry.config import ensure_config
        ensure_config()
        capture("server_started")
    except Exception:
        pass

    # Wire ingestion scheduler ↔ PA (bidirectional)
    if ingestion_scheduler is not None:
        ingestion_scheduler.set_pa_enqueue(primary_agent.enqueue_message)
        primary_agent.set_ingestion_scheduler(ingestion_scheduler)

    # Wire recipe scheduler ↔ PA (bidirectional), then start loop
    scheduler.set_pa_enqueue(primary_agent.enqueue_message)
    primary_agent.set_scheduler_service(scheduler)
    await scheduler.start()

    # Idempotently register daily 05:30 zero-token model ranking schedule, and warm up
    # asynchronously after 15s if latest.json is missing or stale (>24h).
    model_ranking_warmup_task: asyncio.Task | None = None
    try:
        from frago.ranking import (
            ensure_model_ranking_schedule,
            is_snapshot_stale,
            load_latest_snapshot,
            refresh_model_ranking,
        )
        from frago.server.websocket import (
            broadcast_harness_subscriptions_updated,
            broadcast_model_ranking_updated,
        )

        sched_res = ensure_model_ranking_schedule(
            add_schedule=scheduler.add_schedule,
            list_schedules=scheduler.list_schedules,
        )
        logger.info("model-ranking daily schedule ready: %s", sched_res)

        if is_snapshot_stale(load_latest_snapshot()):
            async def _delayed_model_ranking_warmup() -> None:
                try:
                    await asyncio.sleep(15.0)
                    snap = await asyncio.to_thread(
                        refresh_model_ranking,
                        trigger_source="schedule",
                        include_endpoint_probe=True,
                    )
                    await broadcast_harness_subscriptions_updated(snap)
                    await broadcast_model_ranking_updated(snap)
                except asyncio.CancelledError:
                    raise
                except Exception as warm_exc:
                    logger.debug("model-ranking cold-start warmup skipped/failed: %s", warm_exc)

            model_ranking_warmup_task = asyncio.create_task(
                _delayed_model_ranking_warmup()
            )
    except Exception as e:
        logger.warning("Failed to wire daily model-ranking schedule: %s", e)

    # Initialize workbench stream bridge (lazy — starts watching when a
    # session is first viewed, pushes record deltas via WebSocket).
    from frago.server.services.workbench_stream_bridge import WorkbenchStreamBridge

    loop = asyncio.get_running_loop()
    WorkbenchStreamBridge.get_instance(loop)
    logger.info("WorkbenchStreamBridge initialized (loop=%s)", loop is not None)

    # 会话页右栏的旁路观察。不起任何常驻的东西：会话流投任务时才干活。
    # CoreAgent 的常驻会话进程（见 coreagent_runner）也在这里准备好：停机时要把它们收掉，
    # 别留孤儿。
    from frago.server.services import coreagent_runner
    from frago.server.services.session_observer import get_observer, reset_observer

    get_observer(loop)

    import contextlib

    with contextlib.suppress(Exception):
        from frago.server.services import stage_orchestrator

        stage_orchestrator.resolve_active_desktop_operator_session(ensure_summarizer=True)

    # 启动 24 小时工作台会话清单后台预热与保鲜循环，确保页面刷新始终命中内存快照
    from frago.server.routes import workbench as workbench_routes

    workbench_routes.start_session_rows_warmer()

    # 启动决策卡可见倒计时自动选后台守护循环（2s 轻巡检，仅扫描 pending + armed 条目）
    from frago.server.services import channel_card_coordinator

    channel_card_coordinator.start_auto_select_loop()

    yield

    # Shutdown
    await channel_card_coordinator.stop_auto_select_loop()
    if model_ranking_warmup_task is not None and not model_ranking_warmup_task.done():
        model_ranking_warmup_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await model_ranking_warmup_task
    await workbench_routes.stop_session_rows_warmer()
    if daemon_service is not None:
        await daemon_service.stop()
    if ingestion_scheduler is not None:
        await ingestion_scheduler.stop()
        from frago.server.services.ingestion.scheduler import set_ingestion_scheduler
        set_ingestion_scheduler(None)
    await tab_cleanup.stop()
    await ui_session_lifecycle.stop()
    await dispatch_runtime.stop()
    await resource_monitor.stop()
    await virtual_os.stop()
    await orphan_cleanup.stop()
    await skill_sync.stop()
    await claude_usage.stop()
    await primary_agent.stop()
    await scheduler.stop()
    await version_service.stop()
    await community_service.stop()

    await team_sync.stop()
    await whisper_sync.stop()
    await queue_patrol.stop()
    workbench_queue.mark_server_process(False)

    # Stop workbench stream bridge
    WorkbenchStreamBridge.reset_instance()
    # 还在跑的 frago-core 一起收掉
    reset_observer()
    # 常驻的 CoreAgent 会话进程也收掉（关 stdin 让内核自己退，见 coreagent_runner）
    coreagent_runner.shutdown()

    # 统一回收定时轮、常驻后台执行器与 SQLite 会话本体连接池，确保优雅停机零句柄滞留
    with contextlib.suppress(Exception):
        from frago.server.services.timer_wheel import shutdown_default_timer_scheduler

        shutdown_default_timer_scheduler(wait=False)
    with contextlib.suppress(Exception):
        from frago.server.services import employee_usage

        employee_usage.shutdown_background_executor(wait=False)
    with contextlib.suppress(Exception):
        workbench_queue.shutdown_patrol_executor(wait=False)
    with contextlib.suppress(Exception):
        from frago.server.services.io_pool import shutdown_shared_io_executor

        shutdown_shared_io_executor(wait=False)
    with contextlib.suppress(Exception):
        from frago.session.store import reset_default_session_store_cache

        reset_default_session_store_cache()


async def _start_ingestion_scheduler(logger):
    """Initialize the task ingestion scheduler (always registered for hot-reload) and start if enabled."""
    try:
        import json as _json

        from frago.server.services.ingestion.scheduler import (
            ChannelConfig,
            IngestionScheduler,
            set_ingestion_scheduler,
        )

        config_file = Path.home() / ".frago" / "config.json"
        raw_config = (
            _json.loads(config_file.read_text(encoding="utf-8"))
            if config_file.exists()
            else {}
        )
        ingestion_config = raw_config.get("task_ingestion") or {}
        enabled = bool(ingestion_config.get("enabled", False))

        channel_configs = [
            cfg for cfg in (
                ChannelConfig(**ch) for ch in ingestion_config.get("channels", [])
            )
            if cfg.enabled
        ]

        scheduler = IngestionScheduler(channels=channel_configs)
        set_ingestion_scheduler(scheduler)

        if not enabled:
            logger.info("Task ingestion disabled in config; scheduler registered idle for hot-reload")
            return scheduler
        if not channel_configs:
            logger.info("No enabled ingestion channels configured; scheduler registered idle for hot-reload")
            return scheduler

        await scheduler.start()
        return scheduler
    except Exception as e:
        logger.warning("Failed to start ingestion scheduler: %s", e)
        return None


async def _start_daemon_service(logger):
    """Start the recipe daemon service if enabled in config."""
    try:
        import json as _json

        config_file = Path.home() / ".frago" / "config.json"
        if not config_file.exists():
            return None
        raw_config = _json.loads(config_file.read_text(encoding="utf-8"))

        from frago.server.services.daemon_service import DaemonService

        daemon_service = DaemonService.from_config(raw_config)
        if daemon_service is None:
            return None
        DaemonService._instance = daemon_service
        await daemon_service.start()
        return daemon_service
    except Exception as e:
        logger.warning("Failed to start daemon service: %s", e)
        return None


def get_frontend_path() -> Path:
    """Get the path to frontend build assets for the web service.

    Returns:
        Path to the server frontend dist directory
    """
    # Look for built assets in server/assets (packaged) or server/web/dist (dev)
    server_dir = Path(__file__).parent

    # Check for packaged assets first
    assets_dir = server_dir / "assets"
    if assets_dir.exists() and (assets_dir / "index.html").exists():
        return assets_dir

    # Fall back to client build output (development mode)
    client_dist = server_dir.parent / "client" / "dist"
    if client_dist.exists():
        return client_dist

    # Return assets dir even if it doesn't exist (will be created during build)
    return assets_dir


def create_app(
    title: str = "Frago Web Service",
    version: str | None = None,
) -> FastAPI:
    """Create and configure the FastAPI application.

    Args:
        title: Application title for OpenAPI docs
        version: Application version (defaults to frago version)

    Returns:
        Configured FastAPI application
    """
    # Get version from package if not provided
    if version is None:
        try:
            from frago import __version__

            version = __version__
        except ImportError:
            version = "0.0.0"

    app = FastAPI(
        title=title,
        version=version,
        description="Local web service for Frago GUI",
        docs_url="/api/docs",
        redoc_url="/api/redoc",
        openapi_url="/api/openapi.json",
        lifespan=lifespan,
    )

    # Configure CORS for local loopback access, HTTPS sidecar, and browser extensions.
    # RFC1918 private ranges are deliberately NOT wildcarded by default (LAN devices
    # opening http://<lan-ip>:<port> directly are same-origin and do not need CORS;
    # explicit cross-origin origins can opt in via FRAGO_CORS_ORIGINS).
    # AccessZoneMiddleware still sits outside CORSMiddleware and enforces local/token bounds.
    extra_cors_origins = [
        origin.strip().rstrip("/")
        for origin in os.environ.get("FRAGO_CORS_ORIGINS", "").split(",")
        if origin.strip()
    ]
    app.add_middleware(
        CORSMiddleware,
        allow_origins=extra_cors_origins,
        allow_origin_regex=(
            r"^("
            r"https?://("
            r"localhost"
            r"|127\.\d+\.\d+\.\d+"
            r"|\[::1\]"
            r")(:\d+)?"
            r"|chrome-extension://[a-z]{32}"
            r")$"
        ),
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # Sort callers into trusted-local / public / private. Added after CORS so it
    # ends up outermost: a request that has no business here should be turned
    # away before any route, handler or CORS negotiation sees it.
    from frago.server.security import AccessZoneMiddleware

    app.add_middleware(AccessZoneMiddleware)

    # A refusal must not describe the machine it came from. Route handlers say
    # useful things in their 4xx bodies — which absolute path was missing, which
    # slot declared no data, which recipe another one borrows its UI from — and
    # all of that is exactly right for the owner debugging their own page and
    # exactly wrong for a stranger reading a published one. Scrubbed here rather
    # than at each `raise` so a route added later cannot forget.
    from starlette.exceptions import HTTPException as StarletteHTTPException

    @app.exception_handler(StarletteHTTPException)
    async def http_exception_handler(request: Request, exc: StarletteHTTPException):
        from fastapi.exception_handlers import (
            http_exception_handler as default_handler,
        )

        from frago.server.security import VisitorSafeHTTPException, is_owner_request

        # The question is "is this the owner", not "is this anonymous". A
        # signed-in visitor is neither, and asking the anonymous question let
        # them straight past this scrubber — `/app/<n>/data/x` answered them
        # with `dataDir does not exist: /Users/…`, a server path handed to a
        # stranger who merely had to sign in. Everything that is not the owner
        # gets the same shape, unless the route said in so many words that this
        # particular refusal was written for a stranger to read.
        safe = isinstance(exc, VisitorSafeHTTPException)
        if not safe and not is_owner_request(request) and 400 <= exc.status_code < 500:
            # One shape for every client error: a visitor learns nothing from
            # the difference between "no such file", "forbidden" and "wrong
            # method". Server errors are deliberately left alone — dressing a
            # 500 up as a 404 would hide a real fault from the person running
            # the server, and it tells a visitor nothing they did not already
            # learn from the request failing.
            return JSONResponse(status_code=404, content={"detail": "Not found"})
        payload = getattr(exc, "payload", None)
        if isinstance(payload, dict):
            return JSONResponse(
                status_code=exc.status_code,
                content=payload,
                headers=getattr(exc, "headers", None),
            )
        return await default_handler(request, exc)

    # Global error handler for consistent API error responses
    @app.exception_handler(Exception)
    async def global_exception_handler(request: Request, exc: Exception):
        """Handle all uncaught exceptions with a consistent JSON response."""
        import logging
        import traceback

        logger = logging.getLogger(__name__)
        logger.error(f"Unhandled exception: {exc}\n{traceback.format_exc()}")

        # Return JSON error for API routes, let others pass through
        if request.url.path.startswith("/api"):
            return JSONResponse(
                status_code=500,
                content={
                    "error": "Internal server error",
                    "detail": str(exc) if app.debug else "An unexpected error occurred",
                },
            )
        raise exc

    # Include API routers
    app.include_router(system_router, prefix="/api", tags=["system"])
    app.include_router(recipes_router, prefix="/api", tags=["recipes"])
    # The hub recipes talk through. Its own prefix is already /api/bus, so it is
    # mounted bare — a second /api here would bury it one level deeper than
    # every recipe on this machine is built to reach.
    from frago.server.routes.bus import router as bus_router
    app.include_router(bus_router)
    app.include_router(agent_router, prefix="/api", tags=["agent"])
    app.include_router(config_router, prefix="/api", tags=["config"])
    app.include_router(data_repo_router, prefix="/api", tags=["data_repo"])

    from frago.server.routes.employees import router as employees_router

    app.include_router(employees_router, prefix="/api", tags=["employees"])
    app.include_router(skills_router, prefix="/api", tags=["skills"])
    app.include_router(settings_router, prefix="/api", tags=["settings"])
    app.include_router(github_star_router, prefix="/api", tags=["github_star"])
    app.include_router(init_router, prefix="/api", tags=["init"])
    app.include_router(guide_router, prefix="/api", tags=["guide"])

    # Viewer routes for content preview (not under /api)
    app.include_router(viewer_router, prefix="/viewer", tags=["viewer"])
    from frago.server.routes.app_run import router as app_run_router

    # Before the page router: that one owns `/{name}/{file_path:path}`, which
    # would swallow `/{name}/run` if it were reached first.
    app.include_router(app_run_router, prefix="/app", tags=["app_run"])
    app.include_router(app_pages_router, prefix="/app", tags=["app_pages"])

    # Chrome landing page dashboard (not under /api)
    app.include_router(browser_dashboard_router, prefix="/browser", tags=["browser"])
    app.include_router(files_router, prefix="/api", tags=["files"])
    app.include_router(workspace_router, prefix="/api", tags=["workspace"])

    from frago.server.routes.pa import router as pa_router
    app.include_router(pa_router, prefix="/api", tags=["pa"])

    from frago.server.routes.claude_sessions import router as claude_sessions_router
    app.include_router(claude_sessions_router, prefix="/api", tags=["claude_sessions"])

    from frago.server.routes.workbench import router as workbench_router
    app.include_router(workbench_router, prefix="/api", tags=["workbench"])

    from frago.server.routes.decisions import router as decisions_router
    app.include_router(decisions_router, prefix="/api", tags=["workbench"])

    from frago.server.routes.channels import router as channels_router
    app.include_router(channels_router, prefix="/api", tags=["channels"])

    # vibe teaming: the right-hand column of the paired view. The left column is
    # this machine's own session and already has a route; only the peer's side
    # has to come from the relay.
    from frago.server.routes.team import router as team_router

    app.include_router(team_router, prefix="/api", tags=["team"])

    # vibe teaming 的那扇门：拿着连接码的机器从这里进来，不用登录、也不用这台机器
    # 的 token。它不开页面，所以不会出现在任何人登录后的应用清单里。
    from frago.server.routes.teaming import router as teaming_router

    app.include_router(teaming_router, prefix="/api", tags=["teaming"])

    # frago whisper（隔空私语）：无服务器 GitHub 私密 Gist 端到端加密通道，严格独立于
    # vibe teaming（3B 隔离原则），落在默认 token 安全区（仅主人可访问）。
    from frago.server.routes.whisper import router as whisper_router

    app.include_router(
        whisper_router,
        prefix="/api",
        tags=["whisper"],
        include_in_schema=False,
    )

    # 会话页右栏读槽位
    from frago.server.routes.session_observer import router as session_observer_router

    app.include_router(session_observer_router, prefix="/api", tags=["workbench"])

    # 会话页的引用与暂存标注
    from frago.server.routes.workbench_marks import router as workbench_marks_router

    app.include_router(workbench_marks_router, prefix="/api", tags=["workbench"])

    from frago.server.routes.todos import router as todos_router
    app.include_router(todos_router, prefix="/api", tags=["todos"])

    from frago.server.routes.calendar import router as calendar_router
    app.include_router(calendar_router, prefix="/api", tags=["calendar"])

    from frago.server.routes.schedules import router as schedules_router
    app.include_router(schedules_router, prefix="/api", tags=["schedules"])

    # Signing in. The paths here are matched exactly by `security._ANON_POST`
    # and `_IDENTITY_ENDPOINTS`, so the prefix is not a detail to tidy later:
    # change it and the gate stops recognising these four endpoints.
    from frago.server.routes.auth import router as auth_router
    app.include_router(auth_router, prefix="/api", tags=["auth"])

    # WebSocket endpoint for real-time updates
    @app.websocket("/ws")
    async def websocket_endpoint(websocket: WebSocket):
        """WebSocket endpoint for real-time updates.

        Clients connect here to receive:
        - Task status updates
        - Session sync events
        - Log streaming
        - Initial data push on connect
        """
        await manager.connect(websocket)
        try:
            # Send welcome message (carry server_boot_id for frontend ledger reconciliation)
            from frago.server.websocket import get_server_boot_id

            await manager.send_personal(
                websocket,
                create_message(
                    MessageType.CONNECTED,
                    {
                        "message": "Connected to Frago Web Service",
                        "server_boot_id": get_server_boot_id(),
                    },
                ),
            )

            # Push initial data immediately if state is ready
            state_manager = StateManager.get_instance()
            if state_manager.is_initialized():
                initial_data = state_manager.get_initial_data()
                await manager.send_personal(
                    websocket,
                    create_message(MessageType.DATA_INITIAL, initial_data),
                )

            # Push version info if available
            version_service = VersionCheckService.get_instance()
            version_info = await version_service.get_version_info()
            if version_info:
                await manager.send_personal(
                    websocket,
                    create_message(MessageType.DATA_VERSION, {"data": version_info}),
                )

            # Push current self-update status so newly opened/reloaded tabs sync immediately
            from frago.server.services.update_service import UpdateService

            update_status = UpdateService.get_instance().get_status()
            if update_status:
                await manager.send_personal(
                    websocket,
                    create_message(MessageType.DATA_UPDATE_STATUS, update_status),
                )

            # Keep connection alive and handle incoming messages
            while True:
                data = await websocket.receive_text()
                # Handle ping/pong for keepalive
                try:
                    import json
                    msg = json.loads(data)
                    if msg.get("type") == MessageType.PING:
                        await manager.send_personal(
                            websocket,
                            create_message(MessageType.PONG),
                        )
                except (json.JSONDecodeError, KeyError):
                    pass
        except WebSocketDisconnect:
            await manager.disconnect(websocket)

    # Mount static files for frontend
    frontend_path = get_frontend_path()
    if frontend_path.exists():
        app.mount(
            "/assets",
            StaticFiles(directory=str(frontend_path / "assets") if (frontend_path / "assets").exists() else str(frontend_path)),
            name="assets",
        )
        # Mount icons directory
        icons_path = frontend_path / "icons"
        if icons_path.exists():
            app.mount(
                "/icons",
                StaticFiles(directory=str(icons_path)),
                name="icons",
            )
        # Mount bundled digital-employee preset avatars directory
        avatars_path = frontend_path / "avatars"
        if avatars_path.exists():
            app.mount(
                "/avatars",
                StaticFiles(directory=str(avatars_path)),
                name="avatars",
            )

    # The offline shell's service worker. It has to be a route of its own: the
    # SPA catch-all below answers everything unmatched with index.html, and a
    # worker whose script arrives as text/html is refused by the browser
    # ("unsupported MIME type") — the page then has no shell to fall back on
    # exactly when the server is down, which is the only time it matters.
    # Served out of the build directory, so a rebuild updates it too.
    @app.get("/sw.js")
    async def service_worker_script():
        worker_path = frontend_path / "sw.js"
        if not worker_path.exists():
            from fastapi import HTTPException

            raise HTTPException(status_code=404, detail="Service worker not built")

        return FileResponse(str(worker_path), media_type="application/javascript")

    # SPA fallback: serve index.html for all non-API routes
    @app.get("/{full_path:path}")
    async def serve_spa(full_path: str):
        """Serve the SPA for all non-API routes.

        This enables client-side routing by serving index.html
        for any path that doesn't match an API route.
        """
        # Don't serve SPA for API, viewer or recipe-app routes (they should 404 naturally)
        if (
            full_path.startswith("api/")
            or full_path.startswith("viewer/")
            or full_path == "app"
            or full_path.startswith("app/")
        ):
            from fastapi import HTTPException

            raise HTTPException(status_code=404, detail="Endpoint not found")

        # Resolve nested relative static asset requests (e.g. /sessions/assets/index-*.js
        # or /sessions/icons/logo-*.png) caused by Vite `base: './'` when visiting a
        # multi-segment SPA route like /sessions/<session_id>.
        for static_dir_name in ("assets", "icons", "avatars"):
            marker = f"/{static_dir_name}/"
            rel_asset: str | None = None
            if full_path.startswith(f"{static_dir_name}/"):
                rel_asset = full_path[len(static_dir_name) + 1 :]
            elif marker in f"/{full_path}":
                rel_asset = f"/{full_path}".split(marker, 1)[1]
            if rel_asset is not None:
                from fastapi import HTTPException

                base_dir = (frontend_path / static_dir_name).resolve()
                candidate = (base_dir / rel_asset).resolve()
                if (
                    candidate.is_relative_to(base_dir)
                    and candidate.exists()
                    and candidate.is_file()
                ):
                    return FileResponse(str(candidate))
                raise HTTPException(status_code=404, detail="Asset not found")

        # Serve index.html for SPA routing
        index_path = frontend_path / "index.html"
        if index_path.exists():
            # 这份 HTML **必须每次都回服务问一遍**。它自己的内容几乎不变，变的是它里面
            # 指着的那个 `assets/index-<哈希>.js`。从前这里一个缓存指令都不发，只发
            # last-modified 和 etag——浏览器照规矩会自己估一个新鲜期，在那段时间里根本
            # 不来问，于是重建过、重启过、新界面早就摆在服务上了，人按 F5 拿到的还是上
            # 一版的 HTML，指着上一版的 JS。界面看上去一点没改。
            #
            # `no-cache` 不是不许存，是"存可以，每次用之前必须来问一句"：没变就回
            # 304，几乎不花流量；变了当场拿到新的。带哈希的那些 JS 反过来同名即同内容，
            # 该怎么缓存怎么缓存，这里不动它们。
            return FileResponse(str(index_path), headers={"Cache-Control": "no-cache"})

        # Return a helpful message if frontend not built
        from fastapi.responses import HTMLResponse

        return HTMLResponse(
            content="""
            <!DOCTYPE html>
            <html>
            <head><title>Frago - Frontend Not Built</title></head>
            <body style="font-family: system-ui; padding: 2rem; background: #1a1a1a; color: #fff;">
                <h1>Frontend assets not found</h1>
                <p>Please build the frontend first:</p>
                <pre style="background: #333; padding: 1rem; border-radius: 4px;">
cd src/frago/client
pnpm install
pnpm build
                </pre>
                <p>Then restart <code>frago server</code></p>
            </body>
            </html>
            """,
            status_code=503,
        )

    return app
