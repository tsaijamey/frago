"""Which agent CLIs an activated profile can be applied to.

Activating a profile used to mean one thing only: writing it into Claude Code's
settings. That was invisible to the person doing it — the button said
"activate", and they had no way to tell that their other two CLIs were still
running whatever they were running before. Activation now names its targets.

A target is offerable when both halves hold:

- **supported** — frago knows how to put a profile on it. For the CLI agents that
  means their driver writes it into that CLI's own config; a driver that cannot
  carries the reason, and it is shown rather than hidden, because a checkbox that
  is simply missing reads as an oversight.
- **installed** — the thing is actually on this machine. Writing a config file
  for a CLI nobody has does nothing except leave a file behind.

Where a target's own config lives is a property of the kernel, not of this
module: the ontology declares ``profile_mode``. ``file_and_env`` kernels
(Claude Code, Codex, opencode, agy) each keep a file frago writes into.
``native_kernel`` is the built-in CoreAgent, which has no second file — its
config *is* ``~/.frago/profiles.json``, and the profile being activated already
lives there. Activating it therefore means binding the connection on the store's
own role field, which the caller does while it holds the store; nothing external
is written here. Both kinds are the same concept — "write this connection where
that kernel will read it next time" — with only the landing spot following the
kernel.

A third condition belongs to the profile, not the machine: the CLI's driver
names the protocol it speaks (``profile_protocol``), and the profile has to have
a channel on that protocol. codex speaks OpenAI Responses only, so a profile with
nothing but an Anthropic address cannot go there — :func:`missing_channel_reason`
says so in words the page shows next to the checkbox.

The apply/revert knowledge itself lives in each driver, next to that CLI's other
quirks; this module only decides who gets asked and in what order.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
import time
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from frago.init.profile_manager import APIProfile

from frago.ontology.runtime import is_kernel_disabled

_ALL_AGENT_TARGETS: tuple[str, ...] = ("claude", "opencode", "codex", "agy", "coreagent")
_ALL_HARNESS_TARGETS: tuple[str, ...] = ("coreagent", "claude", "codex", "opencode", "agy")

# Active activation targets (excluding temporarily disabled kernels).
AGENT_TARGETS: tuple[str, ...] = tuple(
    t for t in _ALL_AGENT_TARGETS if not is_kernel_disabled(t)
)

# Built-in CoreAgent plus active external Harness CLIs managed on the Settings -> General matrix.
HARNESS_TARGETS: tuple[str, ...] = tuple(
    t for t in _ALL_HARNESS_TARGETS if not is_kernel_disabled(t)
)

DISPLAY_NAMES: dict[str, str] = {
    "coreagent": "CoreAgent",
    "claude": "Claude Code",
    "opencode": "opencode",
    "codex": "Codex CLI",
    "agy": "Antigravity CLI",
}

HARNESS_CONFIG_PATHS: dict[str, str] = {
    "coreagent": "~/.frago/profiles.json",
    "claude": "~/.claude/settings.json",
    "codex": "~/.codex/config.toml",
    "opencode": "~/.config/opencode/opencode.json",
    "agy": "~/.gemini/antigravity-cli/settings.json",
}

HARNESS_PROTOCOLS: dict[str, tuple[str, str]] = {
    "coreagent": ("anthropic", "内置内核 · Anthropic"),
    "claude": ("anthropic", "Anthropic"),
    "codex": ("responses", "OpenAI Responses"),
    "opencode": ("anthropic", "Anthropic"),
    "agy": ("gemini", "Gemini / 厂商 CLI"),
}

# Default activation target when caller names none: never implicitly touch disabled ~/.claude/settings.json.
DEFAULT_TARGETS: tuple[str, ...] = ("coreagent",)


def active_agent_targets() -> tuple[str, ...]:
    """Return active AGENT_TARGETS respecting dynamic DISABLED_AGENT_KERNELS changes."""
    return tuple(t for t in _ALL_AGENT_TARGETS if not is_kernel_disabled(t))


def active_harness_targets() -> tuple[str, ...]:
    """Return active HARNESS_TARGETS respecting dynamic DISABLED_AGENT_KERNELS changes."""
    return tuple(t for t in _ALL_HARNESS_TARGETS if not is_kernel_disabled(t))


@dataclass(frozen=True)
class TargetStatus:
    """One agent CLI's standing as an activation target."""

    agent_type: str
    display_name: str
    supported: bool
    installed: bool
    path: str | None
    unsupported_reason: str | None
    # Which protocol channel of a profile this CLI consumes.
    protocol: str = "anthropic"

    @property
    def selectable(self) -> bool:
        return self.supported and self.installed


def _driver(agent_type: str):
    from frago.agent_driver.driver import load_driver

    return load_driver(agent_type)


def _installed_path(agent_type: str) -> str | None:
    """Where this target lives, or None when it is not on this machine.

    One seam for the whole roster: a native kernel is on the machine when its
    binary is (``agent_core.kernel_installed``, the one judge of that — the
    settings page and the launch path ask the same function), every other
    target when its executable is on PATH.
    """
    if is_native_kernel(agent_type):
        from frago.init.agent_core import kernel_installed

        if not kernel_installed():
            return None
        from frago.init.hook_binary import get_binary_name, get_hook_deploy_path

        return str(get_hook_deploy_path() / get_binary_name())
    from frago.compat import find_agent_cli

    return find_agent_cli(agent_type)


def is_native_kernel(agent_type: str) -> bool:
    """Whether this kernel keeps no config file of its own.

    The answer comes from the ontology's ``profile_mode`` declaration — the one
    place that says how a kernel takes a connection. ``native_kernel`` is the
    built-in CoreAgent: frago's own store is its configuration, so activation
    binds a field instead of writing a file.

    Asking the ontology rather than listing the name here keeps a second kernel
    from needing a second special case.
    """
    from frago.ontology.projectors import get_agent_kernel_metadata

    return get_agent_kernel_metadata(agent_type).get("profile_mode") == "native_kernel"


def target_status(agent_type: str) -> TargetStatus:
    """One target's supported / installed standing, with the reason if not."""
    path = _installed_path(agent_type)
    if is_native_kernel(agent_type):
        # No driver and no external file: the built-in kernel's connection is
        # the store's own field, so there is nothing it could fail to write.
        return TargetStatus(
            agent_type=agent_type,
            display_name=DISPLAY_NAMES.get(agent_type, agent_type),
            supported=True,
            installed=path is not None,
            path=path,
            unsupported_reason=None,
            protocol=HARNESS_PROTOCOLS.get(agent_type, ("anthropic", ""))[0],
        )
    driver = _driver(agent_type)
    return TargetStatus(
        agent_type=agent_type,
        display_name=DISPLAY_NAMES.get(agent_type, agent_type),
        supported=driver.profile_apply is not None,
        installed=path is not None,
        path=path,
        unsupported_reason=(
            None if driver.profile_apply is not None else driver.profile_unsupported_reason
        ),
        protocol=driver.profile_protocol,
    )


_PROTOCOL_NAMES = {
    "anthropic": "Anthropic",
    "responses": "OpenAI Responses",
    "gemini": "Gemini",
}


def can_apply_to(profile: APIProfile, agent_type: str) -> bool:
    """Whether ``profile`` can be applied to ``agent_type``'s local configuration."""
    if is_kernel_disabled(agent_type):
        return False
    from frago.init.profile_manager import KIND_ENDPOINT, KIND_VENDOR_CLI, profile_channel

    if agent_type in ("coreagent", "claude", "opencode"):
        if profile.kind != KIND_ENDPOINT:
            return False
        ch = profile_channel(profile, "anthropic")
        return ch is not None and bool(ch.url)
    if agent_type == "codex":
        if profile.kind != KIND_ENDPOINT:
            return False
        ch = profile_channel(profile, "responses")
        return ch is not None and bool(ch.url)
    if agent_type == "agy":
        if profile.kind == KIND_VENDOR_CLI:
            return profile.agent_type in (None, "", "agy")
        return profile.kind == KIND_ENDPOINT
    return False


def missing_channel_reason(profile: APIProfile, agent_type: str) -> str | None:
    """Why this profile cannot go to this CLI, or None when it has the channel it needs."""
    from frago.init.profile_manager import profile_channel

    if agent_type == "agy" and can_apply_to(profile, "agy"):
        return None
    # The protocol comes from the target's own standing rather than straight off
    # a driver: a native kernel has no driver, and asking one here is how adding
    # it to the roster would blow up in the middle of a validation pass.
    protocol = target_status(agent_type).protocol
    channel = profile_channel(profile, protocol)
    if channel is not None and channel.url:
        return None
    name = DISPLAY_NAMES.get(agent_type, agent_type)
    return (
        f"'{profile.name}' has no {_PROTOCOL_NAMES.get(protocol, protocol)} address, "
        f"which is the only protocol {name} speaks — add one to this profile first"
    )


def check_codex_profile_readiness(profile: APIProfile) -> dict[str, object]:
    """检查一条连接档案应用于 Codex 时的 Responses 协议就绪度与 LightAgent/Observer 辅助角色连通性联动状态。"""
    from frago.init.profile_manager import profile_channel

    resp_ch = profile_channel(profile, "responses")
    anth_ch = profile_channel(profile, "anthropic")
    has_responses = resp_ch is not None and bool(resp_ch.url)
    has_anthropic = anth_ch is not None and bool(anth_ch.url)
    missing_reason = missing_channel_reason(profile, "codex")
    auxiliary_note: str | None = None
    if has_responses and not has_anthropic:
        auxiliary_note = (
            f"'{profile.name}' 仅配置了 OpenAI Responses 通道（供 Codex 使用），未配置 Anthropic 通道；"
            "LightAgent 与 Observer 若未单独绑定含 Anthropic 通道的连接，将在纯终端下自动静默跳过。"
        )
    return {
        "can_apply_to_codex": has_responses,
        "has_responses_channel": has_responses,
        "has_anthropic_channel": has_anthropic,
        "missing_channel_reason": missing_reason,
        "auxiliary_role_note": auxiliary_note,
    }


def list_targets() -> list[TargetStatus]:
    """Every active agent CLI, offerable or not, in display order."""
    return [target_status(agent_type) for agent_type in active_agent_targets()]


def selectable_targets() -> list[str]:
    """The agent types that can actually be activated to right now."""
    return [status.agent_type for status in list_targets() if status.selectable]


def resolve_targets(requested: Sequence[str] | None) -> list[str]:
    """Validate a requested target list, or fall back to safe active default.

    Raises:
        ValueError: With a message meant to be shown to the user as-is.
    """
    if requested is None:
        return list(DEFAULT_TARGETS)

    # Duplicates are the caller being sloppy, not an error; order follows the
    # display order so the stored list is comparable between activations.
    asked = {t.strip() for t in requested if t and t.strip()}
    if not asked:
        raise ValueError("Pick at least one agent CLI to activate this profile on")

    for raw_t in sorted(asked):
        if is_kernel_disabled(raw_t):
            name = DISPLAY_NAMES.get(raw_t, raw_t)
            raise ValueError(f"{name} 当前已临时禁用，无法作为配置激活目标")

    active_targets = active_agent_targets()
    unknown = sorted(asked - set(active_targets))
    if unknown:
        known = ", ".join(active_targets)
        raise ValueError(f"Unknown agent CLI {unknown[0]!r} (expected one of: {known})")

    for agent_type in active_targets:
        if agent_type not in asked:
            continue
        status = target_status(agent_type)
        if not status.supported:
            reason = status.unsupported_reason or "no translation for frago profiles"
            raise ValueError(f"{status.display_name} cannot use frago profiles: {reason}")
        if not status.installed:
            raise ValueError(
                f"{status.display_name} is not installed on this machine — "
                "install it first, or leave it unchecked"
            )

    return [t for t in active_targets if t in asked]


def apply_profile(profile: APIProfile, targets: Sequence[str]) -> None:
    """Write this profile into each target's own config (skipping disabled/native kernels)."""
    for agent_type in targets:
        if is_kernel_disabled(agent_type) or is_native_kernel(agent_type):
            continue
        try:
            apply = _driver(agent_type).profile_apply
        except KeyError:
            continue
        if apply is not None:
            apply(profile)


def revert_targets(targets: Sequence[str]) -> None:
    """Undo activation on each target, restoring what was there before frago."""
    first_error: Exception | None = None
    for agent_type in targets:
        if is_kernel_disabled(agent_type) or is_native_kernel(agent_type):
            continue
        try:
            revert = _driver(agent_type).profile_revert
        except KeyError:
            continue
        if revert is None:
            continue
        try:
            revert()
        except Exception as e:  # noqa: BLE001 - re-raised below
            first_error = first_error or e
    if first_error is not None:
        raise first_error


_NATIVE_MODELS_TTL_S: float = 60.0
_NATIVE_MODELS_CACHE: dict[str, tuple[float, list[dict[str, str]]]] = {}


def clear_native_models_cache(agent_type: str | None = None) -> None:
    """Clear in-process native models cache (all or one harness)."""
    if agent_type is None:
        _NATIVE_MODELS_CACHE.clear()
    else:
        _NATIVE_MODELS_CACHE.pop(agent_type, None)


def apply_native_model(agent_type: str, model: str | None) -> None:
    """Write or clear the top-level native ``model`` key in ``agent_type``'s CLI config.

    Never writes third-party provider / API Key / BASE_URL. No-op for disabled/native kernels
    or drivers without ``native_model_apply``.
    """
    if is_kernel_disabled(agent_type) or is_native_kernel(agent_type):
        return
    try:
        driver = _driver(agent_type)
    except KeyError:
        return
    if driver.native_model_apply is None:
        return
    driver.native_model_apply(model)


def read_native_model(agent_type: str) -> str | None:
    """Read-only probe of ``agent_type``'s persistent CLI config top-level ``model``."""
    if is_kernel_disabled(agent_type) or is_native_kernel(agent_type):
        return None
    try:
        driver = _driver(agent_type)
    except KeyError:
        return None
    if driver.read_native_model is None:
        return None
    try:
        raw = driver.read_native_model()
        return raw.strip() if isinstance(raw, str) and raw.strip() else None
    except Exception:  # noqa: BLE001 — read-only probe must not break settings load
        return None


def list_native_models_with_source(
    agent_type: str,
    *,
    force_refresh: bool = False,
) -> tuple[list[dict[str, str]], str]:
    """Return ``(models, source)`` where ``source`` is ``'live' | 'cache' | 'fallback'``.

    Caches live results per ``agent_type`` for 60s so switching tabs in Settings
    does not repeatedly spawn CLI subprocesses.
    """
    if is_kernel_disabled(agent_type) or is_native_kernel(agent_type):
        return [], "fallback"
    try:
        driver = _driver(agent_type)
    except KeyError:
        return [], "fallback"

    now = time.monotonic()
    if not force_refresh:
        cached = _NATIVE_MODELS_CACHE.get(agent_type)
        if cached is not None and (now - cached[0]) < _NATIVE_MODELS_TTL_S:
            return [dict(item) for item in cached[1]], "cache"

    if driver.list_native_models is not None:
        try:
            items = driver.list_native_models()
            if items:
                normalized = [
                    {
                        "id": str(it.get("id", "")).strip(),
                        "label": str(it.get("label") or it.get("id") or "").strip(),
                    }
                    for it in items
                    if isinstance(it, dict) and str(it.get("id", "")).strip()
                ]
                if normalized:
                    _NATIVE_MODELS_CACHE[agent_type] = (now, normalized)
                    return [dict(item) for item in normalized], "live"
        except Exception:  # noqa: BLE001 — degrade gracefully to known_models
            pass

    fallback = [{"id": m, "label": m} for m in driver.known_models]
    return fallback, "fallback"


def list_native_models(
    agent_type: str,
    *,
    force_refresh: bool = False,
) -> list[dict[str, str]]:
    """Return available native models for ``agent_type`` (with 60s TTL cache)."""
    items, _ = list_native_models_with_source(agent_type, force_refresh=force_refresh)
    return items
