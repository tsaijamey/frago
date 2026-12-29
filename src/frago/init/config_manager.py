"""Main configuration file management module

Provides read and write operations for ~/.frago/config.json with support for partial updates.
Includes one-time migration from api_endpoint in config.json to ~/.claude/settings.json.
"""

import contextlib
import json
import logging
import shutil
import sys
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pydantic import ValidationError

from frago.file_guard import (
    ProtectedFileReadError,
    atomic_write_text,
    has_nonempty_file,
    lkg_path_for,
    locked_file,
)
from frago.init.models import (
    DESKTOP_NARRATION_MODES,
    Config,
    DecisionAutoSelectConfig,
    DesktopConfig,
    NarrationMode,
)

logger = logging.getLogger(__name__)
_SET_ROLE_KERNEL_CONTRACT: Any | None = None

if TYPE_CHECKING:
    from collections.abc import Mapping

# Migration flag file to track if migration has been performed
_MIGRATION_PERFORMED_FLAG = Path.home() / ".frago" / ".api_endpoint_migrated"

# Main configuration file path
CONFIG_PATH = Path.home() / ".frago" / "config.json"

# Legacy fields silently dropped from older config.json (removed alongside
# the multi-device sync stack). Loader emits a stderr warning so users
# notice their value is no longer honoured but startup is not blocked.
_LEGACY_DROPPED_FIELDS = ("sync_repo_url", "sync_max_file_size_mb")


def _drop_legacy_fields(data: dict[str, Any]) -> None:
    """Pop fields no longer defined on Config, with a stderr warning."""
    for field in _LEGACY_DROPPED_FIELDS:
        if field in data:
            print(f"ignoring legacy field: {field}", file=sys.stderr)
            data.pop(field)


def _parse_config_data(data: dict[str, Any]) -> Config:
    _migrate_api_endpoint_if_needed(data)
    _drop_legacy_fields(data)
    return Config(**data)


def load_config(*, raise_on_error: bool = False) -> Config:
    """Load main configuration file

    Returns:
        Config instance

    Notes:
        - If file does not exist, return default configuration
        - If file is corrupted or locked, tries LKG backup first and NEVER overwrites
          existing config with blank defaults on transient read failure
        - Performs one-time migration of api_endpoint to settings.json
    """
    needs_webui_heal = False
    loaded_config: Config | None = None
    with locked_file(CONFIG_PATH, exclusive=False):
        if not CONFIG_PATH.exists():
            return Config()

        try:
            data = json.loads(CONFIG_PATH.read_text(encoding='utf-8'))
            if not isinstance(data, dict):
                raise ValueError("config.json root must be a JSON object")

            config = _parse_config_data(data)

            # 缺省自愈：旧 config.json 缺 webui_sessions 段时先记录标记，退出共享读锁后再拿独占写锁校验并回写，
            # 让 server 启动期生效（spec 20260625-webui-session-lifecycle-mediator）。
            if "webui_sessions" not in data:
                needs_webui_heal = True
            loaded_config = config
        except json.JSONDecodeError as e:
            lkg = lkg_path_for(CONFIG_PATH)
            if lkg.is_file():
                try:
                    lkg_data = json.loads(lkg.read_text(encoding='utf-8'))
                    if isinstance(lkg_data, dict):
                        _backup_corrupted_config(f"json_error_lkg_{e}")
                        logger.warning("config.json JSON error (%s); recovered from LKG backup", e)
                        return _parse_config_data(lkg_data)
                except Exception:
                    pass
            _backup_corrupted_config(f"json_error_{e}")
            if raise_on_error and has_nonempty_file(CONFIG_PATH):
                raise ProtectedFileReadError(
                    f"Refusing to overwrite unreadable existing {CONFIG_PATH}: {e}"
                ) from e
            fallback = Config()
            fallback._from_corrupted_read = True
            return fallback
        except ValidationError as e:
            lkg = lkg_path_for(CONFIG_PATH)
            if lkg.is_file():
                try:
                    lkg_data = json.loads(lkg.read_text(encoding='utf-8'))
                    if isinstance(lkg_data, dict):
                        _backup_corrupted_config("validation_error_lkg")
                        logger.warning(
                            "Config validation failed (%s); recovered from LKG backup", e
                        )
                        return _parse_config_data(lkg_data)
                except Exception:
                    pass
            _backup_corrupted_config("validation_error")
            logger.warning("Config validation failed: %s. Attempting recovery.", e)
            try:
                data = json.loads(CONFIG_PATH.read_text(encoding='utf-8'))
                _drop_legacy_fields(data)
                return _recover_config_from_data(data)
            except Exception as rec_exc:
                if raise_on_error and has_nonempty_file(CONFIG_PATH):
                    raise ProtectedFileReadError(
                        f"Refusing to overwrite invalid existing {CONFIG_PATH}: {rec_exc}"
                    ) from rec_exc
                fallback = Config()
                fallback._from_corrupted_read = True
                return fallback
        except Exception as e:
            lkg = lkg_path_for(CONFIG_PATH)
            if lkg.is_file():
                try:
                    lkg_data = json.loads(lkg.read_text(encoding='utf-8'))
                    if isinstance(lkg_data, dict):
                        _backup_corrupted_config("unknown_error_lkg")
                        return _parse_config_data(lkg_data)
                except Exception:
                    pass
            _backup_corrupted_config("unknown_error")
            if raise_on_error and has_nonempty_file(CONFIG_PATH):
                raise ProtectedFileReadError(
                    f"Refusing to overwrite unreadable existing {CONFIG_PATH}: {e}"
                ) from e
            fallback = Config()
            fallback._from_corrupted_read = True
            return fallback

    if needs_webui_heal:
        with locked_file(CONFIG_PATH, exclusive=True):
            if CONFIG_PATH.exists():
                try:
                    fresh_data = json.loads(CONFIG_PATH.read_text(encoding='utf-8'))
                    if isinstance(fresh_data, dict):
                        fresh_config = _parse_config_data(fresh_data)
                        if "webui_sessions" not in fresh_data:
                            save_config(fresh_config)
                        return fresh_config
                except Exception:
                    pass

    assert loaded_config is not None
    return loaded_config


def get_agent_core() -> str:
    """当前的默认内核（不显式指定 agent-type 时用谁）。

    CLI 的 `--agent-type` 缺省值、HTTP 启动接口的缺省内核都从这里取，
    所以界面上选的东西对两条入口同时生效。配置读不出来时落回 schema 缺省 ——
    内核偏好读失败 NEVER 阻断一次会话启动。**落回值只从 `Config()` 取一份**，
    NEVER 在这里另写一个字面量：两处各写一遍，改缺省的人只会改到其中一处。

    这是 :func:`get_main_agent_kernel` 的旧名。两个名字指向同一件事：主会话的
    默认内核。保留它是为了不让既有调用方改名——改名要动的调用点有几十处，而
    这件事本身没有分歧。
    """
    return get_main_agent_kernel()


def get_main_agent_kernel() -> str:
    """默认主 Agent：人类主控的新建会话默认启动哪一家内核。

    读不出来时落回 schema 缺省，与 `get_agent_core` 同一条取舍：偏好读失败
    NEVER 阻断一次会话启动。
    """
    try:
        config = load_config()
        return config.main_agent_kernel or config.agent_core
    except Exception:
        return Config().agent_core


def get_worker_agent_kernel() -> str | None:
    """默认 Worker 槽位单设的那一家；**跟随默认主 Agent 时回 `None`**。

    回 `None` 而不是「主槽位的值」是刻意的：调用方拿到一个具体内核名，就再也
    分不清「Worker 单设了它」与「Worker 在跟随、而主槽位此刻正好是它」，而这两件
    事在报错文案、界面提示与「改主槽位要不要连带改 Worker」上处置完全不同。
    要「跟随已解析」的那个值用 :func:`resolve_worker_agent_kernel`。
    """
    try:
        return load_config().worker_agent_kernel
    except Exception:
        return None


def resolve_worker_agent_kernel() -> str:
    """Worker 派活这一轮实际落到哪一家：单设了就用它，没单设就跟随默认主 Agent。"""
    return get_worker_agent_kernel() or get_main_agent_kernel()


def set_role_agent_kernel(
    role: str,
    kernel: str,
    *,
    available: "Mapping[str, str] | None" = None,
) -> str:
    """改本机某个角色的默认内核，经本体受控契约写入并落盘。

    **这是唯一的写入入口。** 从前这件事是调用方各自
    ``config.agent_core = x; save_config(config)`` 直改字段，没有任何一处拦得住
    「把一家本机没装的内核设成默认」——故障推迟到下一次开会话时才以驱动层的面目
    出现，人看不出根因是"你设了一个不存在的东西"。现在把闸挂在这里：角色必须属于
    {main, worker}、内核必须属于 AgentKernel 闭集、且本机装得上、连得通，
    否则抛 `ActionContractError`，调用方原样转述。

    ``available`` 不传时现探本机（见 `agent_core.kernel_availability_map`）。
    `kernel` 传 ``follow_main`` 只对 worker 合法，且会落成「槽位为空」——
    不复制主槽位的值。

    返回归一化之后真正落盘的那个值。
    """
    from frago.ontology import (
        OntologyGraph,
        RoleKernelDefaultRuntime,
        build_set_role_agent_kernel_contract,
        get_default_domain_registry,
    )
    from frago.ontology.metamodel import Actor

    global _SET_ROLE_KERNEL_CONTRACT
    if _SET_ROLE_KERNEL_CONTRACT is None:
        _SET_ROLE_KERNEL_CONTRACT = build_set_role_agent_kernel_contract()

    if available is None:
        from frago.init.agent_core import kernel_availability_map

        available = kernel_availability_map()

    runtime = RoleKernelDefaultRuntime(
        graph=OntologyGraph(),
        registry=get_default_domain_registry(),
        contract=_SET_ROLE_KERNEL_CONTRACT,
    )
    initiator = Actor(uid="human:local", actor_kind="HumanPrincipal")

    def _apply(role_id: str, kernel_id: str) -> None:
        _persist_role_kernel(role_id, kernel_id)

    result = runtime.set_role_kernel(
        initiator,
        role_id=role,
        agent_kernel_id=kernel,
        available_kernels=available,
        apply=_apply,
    )
    return str(result["agent_kernel_id"])


def _persist_role_kernel(role_id: str, kernel_id: str) -> None:
    """把契约放行过的角色默认内核落盘（含旧字段 `agent_core` 的同步）。

    只在这一处写。两个名字都显式写一遍，是因为读这份配置的人可能还没升级：
    `Config.__setattr__` 会让它们自动保持一致，这里写出来是为了让这段代码本身
    读得出「旧名也要跟着走」这件事，而不是把它藏在模型层的一个副作用里。
    """
    from frago.init.models import follow_main_sentinel

    with locked_file(CONFIG_PATH, exclusive=True):
        config = load_config(raise_on_error=True)
        if role_id == "worker":
            config.worker_agent_kernel = (
                None if kernel_id == follow_main_sentinel() else kernel_id
            )
        else:
            config.main_agent_kernel = kernel_id
            config.agent_core = kernel_id
        save_config(config)


def get_decision_auto_select_settings() -> DecisionAutoSelectConfig:
    """读取决策卡全局默认倒计时自动选偏好（config.json -> decision_auto_select）。

    零先验默认关闭（enabled=False, default_seconds=180）；读失败安全回退默认关闭态。
    """
    try:
        cfg = load_config().decision_auto_select
        if cfg is not None:
            return cfg.model_copy()
    except Exception:
        pass
    return DecisionAutoSelectConfig()


def get_desktop_settings() -> DesktopConfig:
    """读取虚拟桌面全部持久化配置（声音模式、持续聆听、分辨率、帧率、默认操作员）。

    服务端 config.json 为唯一事实源；读失败时落回 DesktopConfig 默认值。
    """
    try:
        return load_config().desktop.model_copy()
    except Exception:
        return DesktopConfig()


def update_desktop_settings(updates: dict[str, Any]) -> DesktopConfig:
    """部分校验并原子持久化虚拟桌面配置，声音模式变更时通知旁路守护同步游标。"""
    allowed_fields = {
        "narration_mode",
        "continuous_listening",
        "resolution",
        "fps",
        "operator_agent",
    }
    clean_updates = {k: v for k, v in updates.items() if k in allowed_fields}
    if not clean_updates:
        return get_desktop_settings()

    if "narration_mode" in clean_updates:
        mode = clean_updates["narration_mode"]
        if not isinstance(mode, str) or mode not in DESKTOP_NARRATION_MODES:
            raise ValueError(
                f"Invalid narration_mode {mode!r}; expected one of {DESKTOP_NARRATION_MODES}"
            )
    if "continuous_listening" in clean_updates and not isinstance(
        clean_updates["continuous_listening"], bool
    ):
        raise ValueError(
            f"Invalid continuous_listening {clean_updates['continuous_listening']!r}; expected bool"
        )
    if "operator_agent" in clean_updates:
        raw_op = clean_updates["operator_agent"]
        if raw_op is not None:
            from frago.ontology.runtime import is_kernel_disabled

            cleaned_op = str(raw_op).strip().lower()
            if cleaned_op and is_kernel_disabled(cleaned_op):
                raise ValueError(
                    f"desktop operator_agent {raw_op!r} 当前已临时禁用，请选择其他可用内核。"
                )

    with locked_file(CONFIG_PATH, exclusive=True):
        config = load_config(raise_on_error=True)
        prev_mode = config.desktop.narration_mode
        merged = config.desktop.model_dump()
        merged.update(clean_updates)
        next_desktop = DesktopConfig.model_validate(merged)
        config.desktop = next_desktop
        save_config(config)

    if prev_mode != next_desktop.narration_mode:
        with contextlib.suppress(Exception):
            from frago.server.services import stage_orchestrator

            stage_orchestrator.on_narration_mode_changed(prev_mode, next_desktop.narration_mode)

    return next_desktop


def get_desktop_narration_mode() -> NarrationMode:
    """读取虚拟桌面旁路播报模式（broadcast / mute_audio / silent）。

    服务端 config.json 为唯一事实源；读失败时落回 DesktopConfig 默认值 `'broadcast'`。
    """
    try:
        mode = load_config().desktop.narration_mode
        if mode in DESKTOP_NARRATION_MODES:
            return mode
    except Exception:
        pass
    return DesktopConfig().narration_mode


def set_desktop_narration_mode(mode: str) -> NarrationMode:
    """校验并持久化虚拟桌面旁路播报模式，在模式切换时通知活跃的守护线程同步游标。"""
    if not isinstance(mode, str) or mode not in DESKTOP_NARRATION_MODES:
        raise ValueError(
            f"Invalid narration_mode {mode!r}; expected one of {DESKTOP_NARRATION_MODES}"
        )
    updated = update_desktop_settings({"narration_mode": mode})
    return updated.narration_mode


def save_config(config: Config) -> None:
    """Save configuration file atomically under an advisory file lock."""
    with locked_file(CONFIG_PATH, exclusive=True):
        if getattr(config, "_from_corrupted_read", False) and has_nonempty_file(CONFIG_PATH):
            raise ProtectedFileReadError(
                f"Refusing to overwrite existing {CONFIG_PATH} with fallback defaults after read failure."
            )
        config.updated_at = datetime.now()
        config_dict = config.model_dump(mode='json')
        content = json.dumps(config_dict, indent=2, ensure_ascii=False) + '\n'
        atomic_write_text(CONFIG_PATH, content, save_lkg=True)
        config._from_corrupted_read = False


def update_config(updates: dict[str, Any]) -> Config:
    """Partially update configuration file atomically under lock."""
    with locked_file(CONFIG_PATH, exclusive=True):
        config = load_config(raise_on_error=True)

        for key, value in updates.items():
            if hasattr(config, key):
                setattr(config, key, value)

        save_config(config)
        return config


def _backup_corrupted_config(reason: str) -> None:
    """Backup corrupted configuration file

    Args:
        reason: Corruption reason (used in backup filename)
    """
    if not CONFIG_PATH.exists():
        return

    timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
    backup_path = CONFIG_PATH.with_suffix(f'.json.bak.{timestamp}')

    try:
        shutil.copy(CONFIG_PATH, backup_path)
        logger.debug("Backed up corrupted config (%s) to %s", reason, backup_path)
    except Exception:
        pass  # Backup failure does not affect main flow


def _recover_config_from_data(data: dict[str, Any]) -> Config:
    """Recover valid fields from corrupted config data.

    When config validation fails (e.g., invalid auth_method), this function
    preserves critical non-auth fields while resetting auth to a valid state.

    Args:
        data: Raw config data dictionary

    Returns:
        Config instance with recovered fields
    """
    safe_fields: dict[str, Any] = {}

    # Preserve critical non-auth fields that don't affect validation
    preserve_fields = [
        'resources_installed',
        'resources_version',
        'last_resource_update',
        'init_completed',
        'created_at',
        'schema_version',
        'node_version',
        'node_path',
        'npm_version',
        'claude_code_version',
        'claude_code_path',
        'ccr_enabled',
        'ccr_config_path',
    ]

    for field in preserve_fields:
        if field in data and data[field] is not None:
            safe_fields[field] = data[field]

    # Reset auth to valid default state (official without api_endpoint)
    safe_fields['auth_method'] = 'official'
    safe_fields['api_endpoint'] = None

    logger.info("Recovered config fields: %s", list(safe_fields.keys()))
    return Config(**safe_fields)


def _migrate_api_endpoint_if_needed(data: dict[str, Any]) -> None:
    """One-time migration: move api_endpoint from config.json to settings.json

    This migration runs once per installation. It:
    1. Checks if api_endpoint exists in config.json
    2. Checks if settings.json already has ANTHROPIC_API_KEY (skip if so)
    3. Migrates api_endpoint to settings.json
    4. Removes api_endpoint from config.json
    5. Creates a flag file to prevent re-migration

    Args:
        data: Raw config data dictionary (will be modified in place)
    """
    # Skip if migration already performed
    if _MIGRATION_PERFORMED_FLAG.exists():
        # Still need to clear api_endpoint from data if it exists (for validation)
        if "api_endpoint" in data:
            del data["api_endpoint"]
        return

    api_endpoint = data.get("api_endpoint")
    if not api_endpoint:
        # No api_endpoint to migrate, mark as done
        _mark_migration_complete()
        return

    # Import here to avoid circular imports
    from frago.init.configurator import (
        build_claude_env_config,
        ensure_claude_json_for_custom_auth,
        load_claude_settings,
        save_claude_settings,
    )

    # Check if settings.json already has API config
    settings = load_claude_settings()
    if settings.get("env", {}).get("ANTHROPIC_API_KEY"):
        # Already configured in settings.json, just clean up config.json
        logger.info("API config already in settings.json, skipping migration")
        del data["api_endpoint"]
        _save_data_without_api_endpoint(data)
        _mark_migration_complete()
        return

    # Perform migration
    logger.info("Migrating api_endpoint from config.json to settings.json")

    try:
        ep_type = api_endpoint.get("type", "custom")
        api_key = api_endpoint.get("api_key", "")

        if not api_key:
            # No API key to migrate
            logger.warning("api_endpoint has no api_key, skipping migration")
            del data["api_endpoint"]
            _save_data_without_api_endpoint(data)
            _mark_migration_complete()
            return

        # Build env config
        env_config = build_claude_env_config(
            endpoint_type=ep_type,
            api_key=api_key,
            custom_url=api_endpoint.get("url") if ep_type == "custom" else None,
            default_model=api_endpoint.get("default_model"),
            sonnet_model=api_endpoint.get("sonnet_model"),
            haiku_model=api_endpoint.get("haiku_model"),
        )

        # Ensure ~/.claude.json exists
        ensure_claude_json_for_custom_auth()

        # Save to settings.json
        save_claude_settings({"env": env_config})
        logger.info("Successfully migrated API config to ~/.claude/settings.json")

        # Clean up config.json
        del data["api_endpoint"]
        _save_data_without_api_endpoint(data)
        _mark_migration_complete()

    except Exception as e:
        logger.error("Failed to migrate api_endpoint: %s", e)
        # Still remove from data to prevent validation errors
        if "api_endpoint" in data:
            del data["api_endpoint"]


def _save_data_without_api_endpoint(data: dict[str, Any]) -> None:
    """Save config data without api_endpoint field

    Args:
        data: Config data to save (should not contain api_endpoint)
    """
    try:
        CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
        CONFIG_PATH.write_text(
            json.dumps(data, indent=2, ensure_ascii=False) + '\n',
            encoding='utf-8'
        )
    except Exception as e:
        logger.error("Failed to save config after migration: %s", e)


def _mark_migration_complete() -> None:
    """Create flag file to indicate migration is complete"""
    try:
        _MIGRATION_PERFORMED_FLAG.parent.mkdir(parents=True, exist_ok=True)
        _MIGRATION_PERFORMED_FLAG.write_text(
            datetime.now().isoformat(),
            encoding='utf-8'
        )
    except Exception as e:
        logger.warning("Failed to create migration flag: %s", e)
