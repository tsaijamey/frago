"""Connection profile management.

Provides CRUD operations for ~/.frago/profiles.json.

A profile is one usable connection. There are three shapes of connection and
they are not variations of one another:

- ``endpoint`` — a vendor reached with a key frago holds. Its own ``url`` and
  model fields are the Anthropic-protocol door; ``channels`` adds the vendor's
  other doors (OpenAI Responses, for codex) on the same key. This is what a
  profile used to be, and every profile saved before kinds existed is one.
- ``official`` — the agent CLI's own subscription login. It has no endpoint and
  no key: it is what a CLI runs on when frago has written nothing into it. It
  is built on demand rather than stored, so that it cannot be deleted and the
  role pickers always have something to fall back to.
- ``vendor_cli`` — a vendor's own CLI running on its own account (Antigravity).
  Its credential is that CLI's login, not a key frago holds, so
  there is nothing to write into anyone else's config; what a profile of this
  kind carries is which core to run and which model to ask it for.
Two roles consume connections, and they consume them differently:

- **main** — the agent the person talks to. Binding here means writing the
  connection into the agent CLI's own configuration, so sessions started by
  hand pick it up too. That is what ``activate_profile`` has always done, and
  ``active_profile_id`` remains the single record of it — there is no second
  copy of "what main is on" to drift out of step.
- **worker** — the sessions ``frago agent`` starts. Binding here writes nothing
  anywhere; it is read at launch and applied to that one session. Recorded in
  ``worker_profile_id``.

Two more roles are served by frago-core rather than by an agent CLI, and frago-core
can only call a connection that carries its own key:

- **lightagent** — the hook's review passes. Unbound, it keeps what it always
  used: the active profile, else the first saved one. ``lightagent_profile_id``.
- **observer** — the session page's side panel. Unbound, it does not run.
  ``observer_profile_id``.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import platform
import uuid
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field, PrivateAttr

from frago.file_guard import (
    ProtectedFileReadError,
    atomic_write_text,
    backup_corrupted_file,
    has_nonempty_file,
    lkg_path_for,
    locked_file,
)
from frago.init.profile_targets import DEFAULT_TARGETS, is_native_kernel

logger = logging.getLogger(__name__)

PROFILES_PATH = Path.home() / ".frago" / "profiles.json"

# The three shapes of connection. See the module docstring for what separates
# them; the short version is what supplies the credential — frago holds it
# (endpoint), the CLI's own login holds it (official, vendor_cli).
KIND_ENDPOINT = "endpoint"
KIND_OFFICIAL = "official"
KIND_VENDOR_CLI = "vendor_cli"
# Retired 2026-10-09: the WorkBuddy client began writing its login file encrypted,
# and the key never leaves the client's own native store, so frago can no longer
# read the credential. The kind is kept only to recognise records and settings
# written before that — nothing accepts it for new work.
KIND_WORKBUDDY = "workbuddy"
PROFILE_KINDS = (KIND_ENDPOINT, KIND_OFFICIAL, KIND_VENDOR_CLI, KIND_WORKBUDDY)

# A context window is a token count. The floor is low enough for small local
# models and the ceiling is above anything shipping today; both exist to catch
# a typo (1000000000 for 1000000) before it is written into three CLIs.
CONTEXT_WINDOW_MIN = 1_000
CONTEXT_WINDOW_MAX = 10_000_000
# Antigravity CLI (agy 1.4.12) does not accept arbitrary token counts; it only
# accepts these three fixed context window tiers (1x / 1.3x / 1.8x quota) for
# Gemini 4 Argon series models in ~/.gemini/antigravity-cli/settings.json.
AGY_CONTEXT_WINDOW_TIERS = ("256K", "512K", "900K")

# The plain subscription is a fixed id rather than a saved row: nothing about
# it is editable, and a row could be deleted out from under a binding.
OFFICIAL_ID = "official"

MAIN_ROLE = "main"
WORKER_ROLE = "worker"
LIGHTAGENT_ROLE = "lightagent"
OBSERVER_ROLE = "observer"
COREAGENT_ROLE = "coreagent"
ASR_ROLE = "asr"
#: The roles whose connection an agent CLI runs on.
CLI_ROLES = (MAIN_ROLE, WORKER_ROLE)
#: The roles frago-core / desktop ASR asks the model for. They can call a
#: connection with its own key, and nothing else.
FRAGO_CORE_ROLES = (LIGHTAGENT_ROLE, OBSERVER_ROLE, COREAGENT_ROLE, ASR_ROLE)
#: frago-core / ASR role → the profiles.json field it reads from.
_FRAGO_CORE_FIELDS = {
    LIGHTAGENT_ROLE: "lightagent_profile_id",
    OBSERVER_ROLE: "observer_profile_id",
    COREAGENT_ROLE: "coreagent_profile_id",
    ASR_ROLE: "asr_profile_id",
}
ROLE_FIELD_MAP = {
    MAIN_ROLE: "active_profile_id",
    WORKER_ROLE: "worker_profile_id",
    **_FRAGO_CORE_FIELDS,
}
ROLES = CLI_ROLES + FRAGO_CORE_ROLES
_FRAGO_CORE_KINDS = (KIND_ENDPOINT,)


class ProfileChannel(BaseModel):
    """One protocol door onto the same vendor, reached with the profile's own key.

    Only protocols other than Anthropic are stored this way. The Anthropic door
    is the profile's own ``url`` and model fields: frago-core and every writer
    that predates channels read those, so repeating them here would be a second
    copy to drift out of step. :func:`profile_channels` puts the two together.
    """

    protocol: str
    # None on a preset profile means "the preset's address for this protocol".
    url: str | None = None
    # Empty means the same model names as the Anthropic door. Non-empty means this
    # door only serves these — DeepSeek's Responses door takes flash and not pro.
    models: list[str] = Field(default_factory=list)


class APIProfile(BaseModel):
    """One usable connection."""

    id: str = Field(default_factory=lambda: str(uuid.uuid4())[:8])
    name: str
    # Which shape of connection this is. Absent from every profile saved before
    # kinds existed, and those are all endpoint profiles — hence the default.
    kind: str = KIND_ENDPOINT
    endpoint_type: str  # deepseek, aliyun, kimi, minimax, custom
    # Empty for the kinds whose credential is not frago's to hold.
    api_key: str = ""
    url: str | None = None
    # vendor_cli only: which agent CLI to run. Meaningless for the other kinds,
    # where the core is whatever the caller is already running.
    agent_type: str | None = None
    default_model: str | None = None
    sonnet_model: str | None = None
    haiku_model: str | None = None
    # Optional decision endpoint fields read by frago-core (kernel/decision.rs).
    decision_url: str | None = None
    decision_model: str | None = None
    decision_api_key: str | None = None
    # Optional default wire protocol read by frago-core (anthropic or openai).
    wire: str | None = None
    # The model's context window, in tokens. None means "let the CLI decide",
    # which is what every profile saved before this field existed gets. The
    # number is written into each CLI's own config so that a model ID the CLI
    # does not recognise is not silently budgeted at its default window.
    context_window: int | None = None
    # Antigravity CLI (agy 1.4.12) fixed context window tier: "256K" (1x),
    # "512K" (1.3x), or "900K" (1.8x). Only effective on Gemini 4 Argon models.
    agy_context_window: str | None = None
    # endpoint only: the doors besides the Anthropic one. Absent from every
    # profile saved before channels existed, which reads as "Anthropic only"
    # plus whatever the preset table knows about the vendor.
    channels: list[ProfileChannel] = Field(default_factory=list)
    created_at: datetime = Field(default_factory=datetime.now)
    updated_at: datetime = Field(default_factory=datetime.now)


class ProfileStore(BaseModel):
    """Container for all saved profiles."""

    _from_corrupted_read: bool = PrivateAttr(default=False)

    schema_version: str = "1.0"
    # What the main role is bound to: the profile written into the agent CLIs'
    # own configuration. None means nothing was written, which is the plain
    # subscription.
    active_profile_id: str | None = None
    # Which agent CLIs the active profile was written into. Empty when nothing
    # is active. A store written before targets existed has no such key at all,
    # and load_profiles fills it in — see there for why.
    active_targets: list[str] = Field(default_factory=list)
    # What the worker role is bound to. Unlike the main binding this writes
    # nothing anywhere — it is read when `frago agent` opens a session and
    # applied to that session alone, so a worker can run somewhere the person's
    # own agent does not.
    worker_profile_id: str | None = None
    # What the light agent is bound to. None keeps what it always used: the active
    # profile, else the first saved one. frago-core reads this field directly, so
    # it has to be declared here — an undeclared key is dropped on the next save.
    lightagent_profile_id: str | None = None
    # What the session observer is bound to. None means it does not run.
    observer_profile_id: str | None = None
    # What CoreAgent (frago-core's own agent loop) is bound to. None falls back the
    # way the light agent does: the active profile, else the first saved one.
    coreagent_profile_id: str | None = None
    # What desktop voice ASR (speech-to-text) is bound to.
    asr_profile_id: str | None = None
    # Per-harness main session binding: agent_type -> profile_id | "official".
    harness_profiles: dict[str, str] = Field(default_factory=dict)
    # Per-harness worker binding: agent_type -> "follow" | "official" | profile_id.
    worker_harness_profiles: dict[str, str] = Field(default_factory=dict)
    # Per-harness native model selection when bound to "official" (daily session).
    harness_native_models: dict[str, str] = Field(default_factory=dict)
    # Per-harness native model selection when worker is bound to "official".
    worker_harness_native_models: dict[str, str] = Field(default_factory=dict)
    profiles: list[APIProfile] = Field(default_factory=list)


def load_profiles(*, raise_on_error: bool = False) -> ProfileStore:
    """Load profiles from ~/.frago/profiles.json under advisory file lock.

    When an existing non-empty ``profiles.json`` fails to read or parse:
    - Tries LKG backup first (preserving a timestamped copy of the damaged file).
    - If ``raise_on_error=True`` (mutating operations), raises ``ProtectedFileReadError``
      rather than returning an empty store that could later overwrite user profiles.
    - If ``raise_on_error=False`` (read-only queries), returns an empty fallback marked
      ``_from_corrupted_read=True`` which ``save_profiles`` refuses to persist over disk.
    """
    with locked_file(PROFILES_PATH, exclusive=False):
        if not PROFILES_PATH.exists():
            return ProfileStore()

        try:
            data = json.loads(PROFILES_PATH.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError("profiles.json root must be a JSON object")
            store = ProfileStore(**data)
            if data.get("active_profile_id") and "active_targets" not in data:
                store.active_targets = list(DEFAULT_TARGETS)
            return store
        except Exception as e:
            lkg = lkg_path_for(PROFILES_PATH)
            if lkg.is_file():
                try:
                    lkg_data = json.loads(lkg.read_text(encoding="utf-8"))
                    if isinstance(lkg_data, dict):
                        backup_corrupted_file(PROFILES_PATH, reason="profiles_lkg")
                        logger.warning(
                            "profiles.json unreadable (%s); recovered from LKG backup %s",
                            e,
                            lkg,
                        )
                        store = ProfileStore(**lkg_data)
                        if lkg_data.get("active_profile_id") and "active_targets" not in lkg_data:
                            store.active_targets = list(DEFAULT_TARGETS)
                        return store
                except Exception:
                    pass
            if has_nonempty_file(PROFILES_PATH):
                backup_corrupted_file(PROFILES_PATH, reason="profiles_corrupt")
            if raise_on_error and has_nonempty_file(PROFILES_PATH):
                raise ProtectedFileReadError(
                    f"Refusing to fall back to empty ProfileStore for unreadable {PROFILES_PATH}: {e}"
                ) from e
            logger.warning("Failed to load profiles.json: %s. Using empty store.", e)
            fallback = ProfileStore()
            fallback._from_corrupted_read = True
            return fallback


def _materialize_anthropic_url(profile: APIProfile) -> None:
    """Preset connections carry their Anthropic door's address on the record.

    frago-core reads profiles.json directly and has never known the preset
    table, so a preset profile whose ``url`` is blank is unreachable for it:
    the kernel kept its own hard-coded type map, and a type it does not know
    failed at the first turn — volcengine_plan was the first preset shaped
    like that. Writing the preset's address onto the record at save time makes
    the record self-describing, and the next vendor preset needs no kernel
    change. Custom profiles already carry their own ``url`` and are left alone.
    """
    from frago.init.configurator import PRESET_ENDPOINTS

    if profile.kind != KIND_ENDPOINT:
        return
    if profile.url or profile.endpoint_type == "custom":
        return
    url = (PRESET_ENDPOINTS.get(profile.endpoint_type) or {}).get("ANTHROPIC_BASE_URL")
    if url:
        profile.url = url


def save_profiles(store: ProfileStore) -> None:
    """Atomically save profiles to ~/.frago/profiles.json under exclusive lock with 0o600 permissions."""
    for profile in store.profiles:
        _materialize_anthropic_url(profile)
    with locked_file(PROFILES_PATH, exclusive=True):
        if getattr(store, "_from_corrupted_read", False) and has_nonempty_file(PROFILES_PATH):
            raise ProtectedFileReadError(
                f"Refusing to overwrite existing {PROFILES_PATH} with fallback empty ProfileStore."
            )
        if not store.profiles and has_nonempty_file(PROFILES_PATH):
            try:
                existing_raw = json.loads(PROFILES_PATH.read_text(encoding="utf-8"))
                if not isinstance(existing_raw, dict):
                    raise ValueError("profiles.json root is not a JSON object")
            except Exception as exc:
                raise ProtectedFileReadError(
                    f"Refusing to overwrite unreadable existing {PROFILES_PATH} with empty ProfileStore: {exc}"
                ) from exc

        content = json.dumps(store.model_dump(mode="json"), indent=2, ensure_ascii=False) + "\n"
        atomic_write_text(PROFILES_PATH, content, save_lkg=True)
        store._from_corrupted_read = False

        # Set file permissions on Unix
        if platform.system() != "Windows":
            os.chmod(PROFILES_PATH, 0o600)

    with contextlib.suppress(Exception):
        from frago.server.services import coreagent_runner

        coreagent_runner.recycle_for_model_change(reason="profiles_saved")


def official_connection() -> APIProfile:
    """The plain subscription: what a CLI runs on when frago has written nothing.

    Built rather than stored. It carries no endpoint and no key, so there would
    be nothing to save; and if it were a row it could be deleted, leaving both
    role pickers with an id that resolves to nothing and no listed way back to
    the subscription the person started from.
    """
    return APIProfile(
        id=OFFICIAL_ID,
        name="Official subscription",
        kind=KIND_OFFICIAL,
        endpoint_type=KIND_OFFICIAL,
    )


def list_connections() -> list[APIProfile]:
    """Every connection a role can be bound to, subscription first.

    The subscription leads because it is the state everything starts in and
    falls back to; a picker that lists only the saved endpoints makes "just use
    my own login" look like something frago cannot do.
    """
    return [official_connection(), *load_profiles().profiles]


def find_connection(profile_id: str | None) -> APIProfile | None:
    """Resolve an id to a connection, including the built-in subscription."""
    if not profile_id:
        return None
    if profile_id == OFFICIAL_ID:
        return official_connection()
    return get_profile(profile_id)


def profile_channels(profile: APIProfile) -> list[ProfileChannel]:
    """Every protocol door this profile opens, Anthropic first. Empty for non-endpoint kinds.

    The Anthropic door is built from the profile's own fields. A stored channel
    wins over the preset's default for the same protocol; a preset profile with
    nothing stored still gets the preset's other doors, the same way its
    Anthropic address has always come from the preset rather than the record.
    """
    from frago.init.configurator import (
        PRESET_ENDPOINTS,
        PRESET_RESPONSES_CHANNELS,
        PROTOCOL_ANTHROPIC,
        PROTOCOL_RESPONSES,
    )

    if profile.kind != KIND_ENDPOINT:
        return []

    preset = PRESET_ENDPOINTS.get(profile.endpoint_type, {})
    anthropic_models = list(
        dict.fromkeys(
            m
            for m in (profile.default_model, profile.sonnet_model, profile.haiku_model)
            if m
        )
    ) or list(
        dict.fromkeys(
            preset[key]
            for key in (
                "ANTHROPIC_MODEL",
                "ANTHROPIC_DEFAULT_SONNET_MODEL",
                "ANTHROPIC_DEFAULT_HAIKU_MODEL",
            )
            if preset.get(key)
        )
    )
    channels = [
        ProfileChannel(
            protocol=PROTOCOL_ANTHROPIC,
            url=profile.url or preset.get("ANTHROPIC_BASE_URL"),
            models=anthropic_models,
        )
    ]

    stored = {c.protocol: c for c in profile.channels}
    defaults: dict[str, ProfileChannel] = {}
    if spec := PRESET_RESPONSES_CHANNELS.get(profile.endpoint_type):
        defaults[PROTOCOL_RESPONSES] = ProfileChannel(protocol=PROTOCOL_RESPONSES, **spec)
    for protocol in dict.fromkeys([*stored, *defaults]):
        channel = stored.get(protocol) or defaults[protocol]
        default = defaults.get(protocol)
        if not channel.url and default:
            channel = channel.model_copy(update={"url": default.url})
        channels.append(channel)
    return channels


def profile_channel(profile: APIProfile, protocol: str) -> ProfileChannel | None:
    """The door for one protocol, or None when this profile has no such door."""
    return next((c for c in profile_channels(profile) if c.protocol == protocol), None)


def _coerce_channels(channels: Sequence[ProfileChannel | dict] | None) -> list[ProfileChannel]:
    """Channels as they arrive from a caller — models or plain dicts from JSON."""
    return [
        c if isinstance(c, ProfileChannel) else ProfileChannel.model_validate(c)
        for c in channels or ()
    ]


def _validate_channels(
    endpoint_type: str, kind: str, channels: Sequence[ProfileChannel]
) -> None:
    """Reject channel lists that would put a door on the page that does not open.

    Raises:
        ValueError: With a message meant to be shown to the user as-is.
    """
    from frago.init.configurator import (
        CHANNEL_PROTOCOLS,
        PRESET_RESPONSES_CHANNELS,
        PROTOCOL_ANTHROPIC,
        PROTOCOL_RESPONSES,
        validate_endpoint_url,
    )

    if not channels:
        return
    if kind != KIND_ENDPOINT:
        raise ValueError("Only an endpoint connection carries protocol channels")

    seen: set[str] = set()
    for channel in channels:
        if channel.protocol not in CHANNEL_PROTOCOLS:
            raise ValueError(
                f"Unknown channel protocol '{channel.protocol}' "
                f"(expected one of: {', '.join(CHANNEL_PROTOCOLS)})"
            )
        if channel.protocol == PROTOCOL_ANTHROPIC:
            raise ValueError(
                "The Anthropic channel is the profile's own URL and models; "
                "it is not listed again under channels"
            )
        if channel.protocol in seen:
            raise ValueError(f"Channel '{channel.protocol}' is listed twice")
        seen.add(channel.protocol)

        has_default = (
            channel.protocol == PROTOCOL_RESPONSES
            and endpoint_type in PRESET_RESPONSES_CHANNELS
        )
        # A preset profile may leave the address blank and take the preset's;
        # anything else has to name a door that exists.
        if (channel.url or not has_default) and not validate_endpoint_url(channel.url or ""):
            raise ValueError(
                f"The {channel.protocol} channel needs an API URL starting with http:// or https://"
            )
        if any(not (m or "").strip() for m in channel.models):
            raise ValueError(f"The {channel.protocol} channel has a blank model name")


def _validate_profile(
    name: str,
    endpoint_type: str,
    url: str | None,
    kind: str = KIND_ENDPOINT,
    agent_type: str | None = None,
    channels: Sequence[ProfileChannel] = (),
    context_window: int | None = None,
    agy_context_window: str | None = None,
) -> None:
    """Reject the profile shapes that break something later and quietly.

    A nameless profile is unreachable in any list and, worse, is written to
    disk as a null the store cannot parse back — one blank field would take
    every other saved profile down with it. An unknown endpoint type falls
    through to the "custom" branch when settings are built, and a custom
    endpoint with no URL writes a null base URL; neither fails at save time,
    they fail at the first request with a connection error that says nothing
    about which profile caused it. Catching all three here means the person
    editing the profile hears about it while still looking at the form.

    The endpoint checks only apply to endpoint profiles. A vendor_cli profile
    has no endpoint to check and is instead held to naming a core this build
    actually knows how to launch — an unknown core would otherwise fail much
    later, at session open, as "no driver registered".

    Raises:
        ValueError: With a message meant to be shown to the user as-is.
    """
    from frago.init.configurator import PRESET_ENDPOINTS, validate_endpoint_url

    if not (name or "").strip():
        raise ValueError("Profile name cannot be empty")

    if context_window is not None:
        if not isinstance(context_window, int) or isinstance(context_window, bool):
            raise ValueError("Context window must be a whole number of tokens")
        if not CONTEXT_WINDOW_MIN <= context_window <= CONTEXT_WINDOW_MAX:
            raise ValueError(
                f"Context window must be between {CONTEXT_WINDOW_MIN:,} and "
                f"{CONTEXT_WINDOW_MAX:,} tokens"
            )

    if agy_context_window is not None and (
        not isinstance(agy_context_window, str)
        or agy_context_window not in AGY_CONTEXT_WINDOW_TIERS
    ):
        raise ValueError(
            f"Antigravity context window must be one of: {', '.join(AGY_CONTEXT_WINDOW_TIERS)}"
        )

    if kind not in PROFILE_KINDS:
        raise ValueError(f"Unknown profile kind '{kind}' (expected one of: {', '.join(PROFILE_KINDS)})")

    _validate_channels(endpoint_type, kind, channels)

    if kind == KIND_OFFICIAL:
        # There is exactly one subscription connection and frago builds it. A
        # saved copy would be a second, editable, deletable "official" that
        # means something different from the one the pickers fall back to.
        raise ValueError("The official subscription is built in and cannot be saved as a profile")

    if kind == KIND_VENDOR_CLI:
        from frago.agent_driver.driver import registered_drivers

        known = registered_drivers()
        if not agent_type:
            raise ValueError("A vendor CLI profile needs an agent core (e.g. agy)")
        if agent_type not in known:
            raise ValueError(
                f"Unknown agent core '{agent_type}' (known: {', '.join(sorted(known))})"
            )
        return

    if kind == KIND_WORKBUDDY:
        raise ValueError(
            "WorkBuddy 借登录这条连接已下线：客户端升级后把登录文件加密了，钥匙留在客户端自己手里，"
            "frago 读不到凭据。请改用带自己 API key 的连接。"
        )

    if endpoint_type != "custom" and endpoint_type not in PRESET_ENDPOINTS:
        known_types = ", ".join([*PRESET_ENDPOINTS, "custom"])
        raise ValueError(f"Unknown endpoint type '{endpoint_type}' (expected one of: {known_types})")

    if endpoint_type == "custom" and not validate_endpoint_url(url or ""):
        has_valid_channel_url = any(
            validate_endpoint_url(c.url or "") for c in channels
        )
        if not has_valid_channel_url:
            raise ValueError("A custom endpoint needs an API URL starting with http:// or https://")


def _sync_agy_context_window(profile: APIProfile, *, force_clear: bool = False) -> None:
    """When a profile carries or clears an Antigravity context window tier,
    sync that tier into ~/.gemini/antigravity-cli/settings.json without touching
    agy's own login or model fields."""
    if profile.agy_context_window is None and not force_clear:
        return
    try:
        from frago.agent_driver.drivers.agy import apply_agy_context_window

        apply_agy_context_window(profile.agy_context_window)
    except Exception:
        logger.warning("Failed to sync agy context window for profile %s", profile.id, exc_info=True)


def add_profile(profile: APIProfile) -> ProfileStore:
    """Add a new profile and save.

    Raises:
        ValueError: If the endpoint type / URL combination is unusable.
    """
    _validate_profile(
        profile.name,
        profile.endpoint_type,
        profile.url,
        profile.kind,
        profile.agent_type,
        profile.channels,
        profile.context_window,
        profile.agy_context_window,
    )
    with locked_file(PROFILES_PATH, exclusive=True):
        store = load_profiles(raise_on_error=True)
        store.profiles.append(profile)
        save_profiles(store)
    if profile.agy_context_window and (
        (profile.kind == KIND_VENDOR_CLI and profile.agent_type == "agy")
        or store.active_profile_id is None
    ):
        _sync_agy_context_window(profile)
    return store


def update_profile(profile_id: str, updates: dict) -> ProfileStore:
    """Update an existing profile's fields.

    If the edited profile is the active one, the change is re-applied to every
    agent CLI it was activated on. Without that, editing the profile that is
    currently in force saved the new model to disk and left the old one
    running: the UI said "saved", and the next session still talked to the
    endpoint the user thought they had just replaced. The stored target list is
    passed back in so that re-applying does not quietly narrow an activation
    that covered several CLIs down to Claude Code alone.

    Args:
        profile_id: Profile ID to update.
        updates: Dict of fields to update. Keys that don't exist are ignored.
                 api_key=None or api_key="" means keep existing key.

    Raises:
        ValueError: If profile not found, or the result would be unusable.
    """
    if "channels" in updates:
        updates = {**updates, "channels": _coerce_channels(updates["channels"])}

    with locked_file(PROFILES_PATH, exclusive=True):
        store = load_profiles(raise_on_error=True)
        for profile in store.profiles:
            if profile.id == profile_id:
                previous_agy_window = profile.agy_context_window
                _validate_profile(
                    updates.get("name", profile.name),
                    updates.get("endpoint_type") or profile.endpoint_type,
                    updates.get("url", profile.url),
                    updates.get("kind") or profile.kind,
                    updates.get("agent_type", profile.agent_type),
                    updates.get("channels", profile.channels),
                    updates.get("context_window", profile.context_window),
                    updates.get("agy_context_window", profile.agy_context_window),
                )
                for key, value in updates.items():
                    if key == "api_key" and not value:
                        continue  # Preserve existing key
                    if hasattr(profile, key) and key not in ("id", "created_at"):
                        setattr(profile, key, value)
                profile.updated_at = datetime.now()
                save_profiles(store)

                if store.active_profile_id == profile_id:
                    activate_profile(profile_id, store.active_targets or None)
                    if previous_agy_window and profile.agy_context_window is None:
                        _sync_agy_context_window(profile, force_clear=True)
                else:
                    from frago.init.profile_targets import apply_profile

                    bound_harnesses = [
                        t for t, pid in store.harness_profiles.items() if pid == profile_id
                    ]
                    if bound_harnesses:
                        apply_profile(profile, bound_harnesses)
                    if "agy_context_window" in updates and (
                        profile.agy_context_window != previous_agy_window
                    ):
                        _sync_agy_context_window(
                            profile,
                            force_clear=bool(previous_agy_window and profile.agy_context_window is None),
                        )
                return store

    raise ValueError(f"Profile not found: {profile_id}")


def delete_profile(profile_id: str) -> ProfileStore:
    """Delete a profile. If active, sets active_profile_id to None
    but does NOT clear the agent CLIs it was written into.

    Raises:
        ValueError: If profile not found.
    """
    with locked_file(PROFILES_PATH, exclusive=True):
        store = load_profiles(raise_on_error=True)

        original_len = len(store.profiles)
        store.profiles = [p for p in store.profiles if p.id != profile_id]

        if len(store.profiles) == original_len:
            raise ValueError(f"Profile not found: {profile_id}")

        if store.active_profile_id == profile_id:
            store.active_profile_id = None
            store.active_targets = []

        if store.worker_profile_id == profile_id:
            store.worker_profile_id = None
        if store.lightagent_profile_id == profile_id:
            store.lightagent_profile_id = None
        if store.observer_profile_id == profile_id:
            store.observer_profile_id = None
        if store.coreagent_profile_id == profile_id:
            store.coreagent_profile_id = None
        if store.asr_profile_id == profile_id:
            store.asr_profile_id = None
        for k, v in list(store.harness_profiles.items()):
            if v == profile_id:
                store.harness_profiles[k] = OFFICIAL_ID
        for k, v in list(store.worker_harness_profiles.items()):
            if v == profile_id:
                store.worker_harness_profiles[k] = "follow"

        save_profiles(store)
        return store


def get_profile(profile_id: str) -> APIProfile | None:
    """Get a single profile by ID."""
    store = load_profiles()
    for profile in store.profiles:
        if profile.id == profile_id:
            return profile
    return None


def resolve_asr_profile() -> APIProfile | None:
    """Resolve the APIProfile configured for desktop voice ASR from ~/.frago/profiles.json."""
    store = load_profiles()
    by_id = {p.id: p for p in store.profiles}
    if store.asr_profile_id and store.asr_profile_id in by_id:
        bound = by_id[store.asr_profile_id]
        if (bound.api_key or "").strip():
            return bound
    for p in store.profiles:
        if not (p.api_key or "").strip():
            continue
        name_l = (p.name or "").lower()
        url_l = (p.url or "").lower()
        model_l = (p.default_model or "").lower()
        if "groq" in name_l or "api.groq.com" in url_l or "whisper" in model_l:
            return p
    return None


def activate_profile(
    profile_id: str, targets: Sequence[str] | None = None
) -> list[str]:
    """Activate a profile on the chosen agent CLIs.

    Each target gets this profile written into its own configuration, so that
    sessions the person starts by hand pick it up too — not just the ones frago
    launches.

    Args:
        profile_id: Profile to activate.
        targets: Agent CLIs to write it into. ``None`` keeps the historical
            behavior (Claude Code only), so callers that predate targets are
            unaffected.

    Returns:
        The targets the profile is now active on.

    Raises:
        ValueError: If the profile is not found, or a requested target cannot
            take a frago profile / is not installed here.
    """
    from frago.init.config_manager import load_config, save_config
    from frago.init.profile_targets import apply_profile, resolve_targets, revert_targets

    # Validate the profile itself before probing local CLI targets so that
    # missing / retired / non-activatable profiles are refused consistently
    # even on machines where target CLIs are not installed (and still before
    # touching any configuration file).
    with locked_file(PROFILES_PATH, exclusive=True):
        store = load_profiles(raise_on_error=True)
        profile = None
        for p in store.profiles:
            if p.id == profile_id:
                profile = p
                break

        if not profile:
            raise ValueError(f"Profile not found: {profile_id}")

        if profile.kind == KIND_VENDOR_CLI:
            raise ValueError(
                f"'{profile.name}' runs on {profile.agent_type}'s own account, so frago has "
                "nothing to write into another CLI's configuration. It can be bound to the "
                "worker role, or started directly as your own agent."
            )
        if profile.kind == KIND_WORKBUDDY:
            raise ValueError(
                "WorkBuddy 借登录这条连接已下线，不能写进任何 CLI 的配置。"
            )

        resolved = resolve_targets(targets)

        from frago.init.profile_targets import missing_channel_reason

        for target in resolved:
            reason = missing_channel_reason(profile, target)
            if reason:
                raise ValueError(reason)

        previous_active_profile = next(
            (p for p in store.profiles if p.id == store.active_profile_id), None
        )
        previous = list(store.active_targets)
        apply_profile(profile, resolved)
        _sync_agy_context_window(
            profile,
            force_clear=bool(
                previous_active_profile
                and previous_active_profile.agy_context_window
                and profile.agy_context_window is None
            ),
        )

        dropped = [t for t in previous if t not in resolved]
        if dropped:
            revert_targets(dropped)

        if "claude" in resolved:
            config = load_config()
            config.auth_method = "custom"
            config.api_endpoint = None
            save_config(config)
        elif "claude" in dropped:
            config = load_config()
            config.auth_method = "official"
            config.api_endpoint = None
            save_config(config)

        store.active_profile_id = profile_id
        store.active_targets = resolved
        for t in resolved:
            store.harness_profiles[t] = profile_id
        for t in dropped:
            store.harness_profiles[t] = OFFICIAL_ID
        if any(is_native_kernel(t) for t in resolved):
            store.coreagent_profile_id = profile_id
        elif any(is_native_kernel(t) for t in dropped):
            store.coreagent_profile_id = None
        save_profiles(store)
        return resolved


def deactivate_profile(targets: Sequence[str] | None = None) -> list[str]:
    """Deactivate the current profile, restoring each target's own config.

    Args:
        targets: Agent CLIs to hand back. ``None`` means all the ones this
            profile is currently active on.

    Returns:
        The targets that were handed back.
    """
    from frago.init.config_manager import load_config, save_config
    from frago.init.profile_targets import DEFAULT_TARGETS, revert_targets

    with locked_file(PROFILES_PATH, exclusive=True):
        store = load_profiles(raise_on_error=True)
        active = list(store.active_targets) or list(DEFAULT_TARGETS)
        for t, pid in store.harness_profiles.items():
            if is_native_kernel(t):
                continue
            if pid and pid != OFFICIAL_ID and t not in active:
                active.append(t)
        handing_back = [t for t in active if t in targets] if targets is not None else active

        revert_targets(handing_back)

        if "claude" in handing_back:
            config = load_config()
            config.auth_method = "official"
            config.api_endpoint = None
            save_config(config)

        for t in handing_back:
            store.harness_profiles[t] = OFFICIAL_ID
        remaining = [t for t in active if t not in handing_back]
        store.active_targets = remaining
        if not remaining:
            store.active_profile_id = None
        if any(is_native_kernel(t) for t in handing_back):
            store.coreagent_profile_id = None
        save_profiles(store)
        return handing_back


def get_harness_main_binding(store: ProfileStore, agent_type: str) -> str:
    """Resolve the active daily-session profile ID for ``agent_type`` (or ``"official"``)."""
    profile_ids = {p.id for p in store.profiles}
    if agent_type == "coreagent":
        pid = store.harness_profiles.get("coreagent")
        if pid:
            if pid == OFFICIAL_ID:
                return OFFICIAL_ID
            if pid in profile_ids:
                return pid
        if store.coreagent_profile_id and store.coreagent_profile_id in profile_ids:
            return store.coreagent_profile_id
        return OFFICIAL_ID
    if agent_type in store.harness_profiles:
        pid = store.harness_profiles[agent_type]
        if pid == OFFICIAL_ID or pid not in profile_ids:
            return OFFICIAL_ID
        return pid
    if (
        store.active_profile_id
        and store.active_profile_id in profile_ids
        and agent_type in (store.active_targets or list(DEFAULT_TARGETS))
    ):
        return store.active_profile_id
    return OFFICIAL_ID


def get_harness_worker_binding(store: ProfileStore, agent_type: str) -> str:
    """Resolve the worker binding for ``agent_type`` (``"follow"``, ``"official"``, or a profile_id)."""
    profile_ids = {p.id for p in store.profiles}
    if agent_type in store.worker_harness_profiles:
        val = store.worker_harness_profiles[agent_type]
        if val in ("follow", OFFICIAL_ID):
            return val
        if val in profile_ids:
            return val
        return "follow"
    if store.worker_profile_id and store.worker_profile_id in profile_ids:
        return store.worker_profile_id
    return "follow"


def resolve_worker_profile(agent_type: str | None = None) -> APIProfile:
    """Resolve the connection a worker session runs on for ``agent_type``."""
    from frago.init.profile_targets import active_harness_targets

    store = load_profiles()
    by_id = {p.id: p for p in store.profiles}
    if agent_type:
        binding = get_harness_worker_binding(store, agent_type)
        if binding == OFFICIAL_ID:
            return official_connection()
        if binding != "follow" and binding in by_id:
            return by_id[binding]
        if agent_type == "coreagent":
            main_id = get_harness_main_binding(store, "coreagent")
            if main_id != OFFICIAL_ID and main_id in by_id:
                return by_id[main_id]
        return official_connection()

    if store.worker_profile_id and store.worker_profile_id in by_id:
        return by_id[store.worker_profile_id]
    for target in active_harness_targets():
        val = store.worker_harness_profiles.get(target)
        if val and val not in ("follow", OFFICIAL_ID) and val in by_id:
            return by_id[val]
    return official_connection()


_UNSET: Any = object()


def get_harness_native_model(
    store: ProfileStore,
    agent_type: str,
    role: str = MAIN_ROLE,
) -> str | None:
    """Read the configured native-login model for ``agent_type`` on ``role`` ('main' | 'worker')."""
    mapping = (
        store.worker_harness_native_models
        if role == WORKER_ROLE
        else store.harness_native_models
    )
    raw = mapping.get(agent_type)
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return None


def resolve_harness_effective_model(
    agent_type: str,
    role: str = MAIN_ROLE,
    *,
    explicit_model: str | None = None,
    store: ProfileStore | None = None,
) -> str | None:
    """Resolve the effective model for ``agent_type`` on ``role`` via the ontology projector."""
    from frago.ontology.projectors import project_effective_harness_model

    loaded = store if store is not None else load_profiles()
    by_id = {p.id: p for p in loaded.profiles}
    main_binding = get_harness_main_binding(loaded, agent_type)
    worker_binding = get_harness_worker_binding(loaded, agent_type)

    active_binding = worker_binding if role == WORKER_ROLE and worker_binding != "follow" else main_binding
    profile_model: str | None = None
    if active_binding not in (OFFICIAL_ID, "follow") and active_binding in by_id:
        profile_model = by_id[active_binding].default_model

    return project_effective_harness_model(
        agent_type,
        role,
        explicit_model=explicit_model,
        main_binding=main_binding,
        worker_binding=worker_binding,
        main_native_model=get_harness_native_model(loaded, agent_type, MAIN_ROLE),
        worker_native_model=get_harness_native_model(loaded, agent_type, WORKER_ROLE),
        profile_model=profile_model,
    )


def bind_harness(
    agent_type: str,
    role: str,
    profile_id: str,
    *,
    native_model: Any = _UNSET,
) -> APIProfile | None:
    """Bind a specific harness CLI's ``main`` (daily session) or ``worker`` role independently."""
    from frago.init.profile_targets import active_harness_targets

    harness_targets = active_harness_targets()
    if agent_type not in harness_targets:
        raise ValueError(
            f"Unknown harness '{agent_type}' (expected one of: {', '.join(harness_targets)})"
        )
    if role not in (MAIN_ROLE, WORKER_ROLE):
        raise ValueError(f"Unknown harness role '{role}' (expected 'main' or 'worker')")

    with locked_file(PROFILES_PATH, exclusive=True):
        return _bind_harness_locked(agent_type, role, profile_id, native_model=native_model)


def _bind_harness_locked(
    agent_type: str,
    role: str,
    profile_id: str,
    *,
    native_model: Any = _UNSET,
) -> APIProfile | None:
    from frago.init.config_manager import load_config, save_config
    from frago.init.profile_targets import (
        active_harness_targets,
        apply_native_model,
        apply_profile,
        can_apply_to,
        missing_channel_reason,
        revert_targets,
    )

    store = load_profiles(raise_on_error=True)
    by_id = {p.id: p for p in store.profiles}

    if agent_type == "coreagent":
        if role == MAIN_ROLE:
            if not profile_id or profile_id == OFFICIAL_ID:
                store.coreagent_profile_id = None
                store.harness_profiles["coreagent"] = OFFICIAL_ID
                save_profiles(store)
                return official_connection()
            profile = by_id.get(profile_id)
            if profile is None:
                raise ValueError(f"Profile not found: {profile_id}")
            if profile.kind == KIND_WORKBUDDY:
                raise ValueError("WorkBuddy 借登录这条连接已下线，frago-core 读不到它的凭据。")
            if profile.kind == KIND_VENDOR_CLI:
                raise ValueError(
                    "CoreAgent 为内置内核，需绑定带 API 密钥的 AI 服务商（无法借用厂商 CLI 登录）"
                )
            if not can_apply_to(profile, "coreagent"):
                raise ValueError("所选服务商缺少 Anthropic 协议通道")
            store.coreagent_profile_id = profile.id
            store.harness_profiles["coreagent"] = profile.id
            save_profiles(store)
            return profile

        if not profile_id or profile_id == "follow":
            store.worker_harness_profiles["coreagent"] = "follow"
            save_profiles(store)
            return None
        if profile_id == OFFICIAL_ID:
            store.worker_harness_profiles["coreagent"] = OFFICIAL_ID
            save_profiles(store)
            return official_connection()
        profile = by_id.get(profile_id)
        if profile is None:
            raise ValueError(f"Profile not found: {profile_id}")
        if profile.kind == KIND_WORKBUDDY:
            raise ValueError("WorkBuddy 借登录这条连接已下线，frago-core 读不到它的凭据。")
        if profile.kind == KIND_VENDOR_CLI:
            raise ValueError(
                "CoreAgent 为内置内核，需绑定带 API 密钥的 AI 服务商（无法借用厂商 CLI 登录）"
            )
        if not can_apply_to(profile, "coreagent"):
            raise ValueError("所选服务商缺少 Anthropic 协议通道")
        store.worker_harness_profiles["coreagent"] = profile.id
        save_profiles(store)
        return profile

    # Materialize any legacy active_targets into harness_profiles before mutating one row
    if store.active_profile_id and store.active_profile_id in by_id:
        for t in store.active_targets or list(DEFAULT_TARGETS):
            store.harness_profiles.setdefault(t, store.active_profile_id)

    if native_model is not _UNSET:
        cleaned_native = str(native_model or "").strip()
        target_map = (
            store.worker_harness_native_models
            if role == WORKER_ROLE
            else store.harness_native_models
        )
        if cleaned_native:
            target_map[agent_type] = cleaned_native
        else:
            target_map.pop(agent_type, None)

    if role == MAIN_ROLE:
        if not profile_id or profile_id == OFFICIAL_ID:
            revert_targets([agent_type])
            effective_native = get_harness_native_model(store, agent_type, MAIN_ROLE)
            if native_model is not _UNSET or effective_native is not None:
                apply_native_model(agent_type, effective_native)
            if agent_type == "claude":
                config = load_config()
                config.auth_method = "official"
                config.api_endpoint = None
                save_config(config)
            store.harness_profiles[agent_type] = OFFICIAL_ID
            store.active_targets = [t for t in store.active_targets if t != agent_type]
            active_non_official = [
                (t, pid)
                for t in active_harness_targets()
                if t != "coreagent"
                and (pid := store.harness_profiles.get(t))
                and pid != OFFICIAL_ID
                and pid in by_id
            ]
            if not active_non_official:
                store.active_profile_id = None
                store.active_targets = []
            elif store.active_profile_id not in {pid for _, pid in active_non_official}:
                store.active_profile_id = active_non_official[0][1]
            save_profiles(store)
            return official_connection()

        profile = by_id.get(profile_id)
        if profile is None:
            raise ValueError(f"Profile not found: {profile_id}")
        if profile.kind == KIND_WORKBUDDY:
            raise ValueError(
                "WorkBuddy 借登录这条连接已下线：客户端升级后把登录文件加密了，frago 读不到凭据。"
            )
        if profile.kind == KIND_VENDOR_CLI and (
            agent_type != "agy" or profile.agent_type not in (None, "", "agy")
        ):
            raise ValueError("厂商 CLI 账号仅可用于对应工具或派活 Worker")
        if not can_apply_to(profile, agent_type):
            reason = missing_channel_reason(profile, agent_type)
            raise ValueError(
                reason or f"Profile '{profile.name}' cannot be applied to {agent_type}"
            )

        apply_profile(profile, [agent_type])
        if agent_type == "agy" or profile.agy_context_window:
            _sync_agy_context_window(profile)
        if agent_type == "claude":
            config = load_config()
            config.auth_method = "custom"
            config.api_endpoint = None
            save_config(config)

        store.harness_profiles[agent_type] = profile.id
        if agent_type == "claude" or not store.active_profile_id:
            store.active_profile_id = profile.id
        if agent_type not in store.active_targets:
            store.active_targets = [*store.active_targets, agent_type]
        save_profiles(store)
        return profile

    # role == "worker"
    if not profile_id or profile_id == "follow":
        store.worker_harness_profiles[agent_type] = "follow"
        if agent_type == "claude":
            store.worker_profile_id = None
        save_profiles(store)
        return None
    if profile_id == OFFICIAL_ID:
        store.worker_harness_profiles[agent_type] = OFFICIAL_ID
        if agent_type == "claude":
            store.worker_profile_id = None
        save_profiles(store)
        return official_connection()

    profile = by_id.get(profile_id)
    if profile is None:
        raise ValueError(f"Profile not found: {profile_id}")
    if profile.kind == KIND_WORKBUDDY:
        raise ValueError(
            "WorkBuddy 借登录这条连接已下线：客户端升级后把登录文件加密了，frago 读不到凭据。"
        )
    if profile.kind == KIND_ENDPOINT and agent_type in ("claude", "opencode", "codex"):
        reason = missing_channel_reason(profile, agent_type)
        if reason:
            raise ValueError(reason)

    store.worker_harness_profiles[agent_type] = profile.id
    if agent_type == "claude":
        store.worker_profile_id = profile.id
    save_profiles(store)
    return profile


def role_binding_id(role: str) -> str | None:
    """The raw id a role is bound to, or None when it is on the subscription.

    Reads the main binding out of ``active_profile_id`` rather than a field of
    its own. Main's binding *is* the activation — the profile written into the
    agent CLIs' configuration — and a second field recording the same fact
    would be a second truth to keep in step with it.
    """
    if role not in ROLES:
        raise ValueError(f"Unknown role '{role}' (expected one of: {', '.join(ROLES)})")
    store = load_profiles()
    stored = getattr(store, ROLE_FIELD_MAP[role], None)
    if role in FRAGO_CORE_ROLES:
        # These only ever name a saved row: the subscription is not one, and
        # frago-core could not call it anyway.
        return stored if stored and get_profile(stored) else None
    # An id left behind by a profile that no longer exists reads as unbound,
    # which is also what actually happens at launch.
    return stored if find_connection(stored) else None


def role_connection(role: str) -> APIProfile:
    """What an agent-CLI role runs on right now. Unbound resolves to the subscription.

    The two frago-core roles have no subscription to fall back to; ask
    :func:`role_view` for them.
    """
    if role in FRAGO_CORE_ROLES:
        raise ValueError(f"'{role}' has no subscription to fall back to; use role_view()")
    return find_connection(role_binding_id(role)) or official_connection()


def role_view(role: str) -> APIProfile | None:
    """What a role runs on right now, resolved the way the thing running it does.

    - main / worker: the bound connection, else the subscription.
    - lightagent: the bound connection, else what frago-core falls back to — the
      active profile, else the first saved one. Shown as-is even when frago-core
      cannot call it, so the page says what will actually be tried.
    - observer: the bound connection, else nothing. An unbound observer does not run.
    - coreagent: like the light agent — the bound connection, else the active
      profile, else the first saved one.
    - asr: the bound connection, else the auto-matched Groq/Whisper profile from
      :func:`resolve_asr_profile`.
    """
    if role in CLI_ROLES:
        return role_connection(role)
    bound = role_binding_id(role)
    if bound:
        return get_profile(bound)
    if role == OBSERVER_ROLE:
        return None
    if role == ASR_ROLE:
        return resolve_asr_profile()
    store = load_profiles()
    active = next((p for p in store.profiles if p.id == store.active_profile_id), None)
    return active or (store.profiles[0] if store.profiles else None)


def bind_role(
    role: str, profile_id: str | None = None, targets: Sequence[str] | None = None
) -> APIProfile | None:
    """Point a role at a connection.

    The two roles differ in what binding *does*, not just in what it records:

    - **main** writes the connection into the agent CLIs' own configuration, so
      it is the same act as activating, and binding the subscription is the
      same act as deactivating. ``targets`` says which CLIs, exactly as it does
      for ``activate_profile``.
    - **worker** only records the choice. Nothing is written anywhere; the
      binding is read when ``frago agent`` opens a session and applied to that
      session alone.

    A vendor CLI connection can only be bound to the worker role. Its
    credential is that CLI's own login, so there is nothing frago could write
    into Claude Code to put the person's own agent on it — the honest answer is
    to say so rather than to accept the binding and change nothing.

    The frago-core / ASR roles only record the choice, like worker. An empty id or
    the subscription unbinds them: the light agent goes back to what it always
    used, the observer stops, and ASR falls back to auto-matching.

    Returns:
        The connection now bound to that role; None when a frago-core / ASR role
        was unbound.

    Raises:
        ValueError: Unknown role, unknown profile, or a binding this kind of
            connection cannot serve.
    """
    if role not in ROLES:
        raise ValueError(f"Unknown role '{role}' (expected one of: {', '.join(ROLES)})")

    normalized_id = profile_id or ""
    if role in FRAGO_CORE_ROLES:
        return _bind_frago_core_role(role, normalized_id)

    connection = find_connection(normalized_id)
    if connection is None:
        raise ValueError(f"Profile not found: {normalized_id}")
    if connection.kind == KIND_WORKBUDDY:
        raise ValueError(
            "WorkBuddy 借登录这条连接已下线：客户端升级后把登录文件加密了，frago 读不到凭据。"
        )

    if role == MAIN_ROLE:
        if connection.kind == KIND_VENDOR_CLI:
            raise ValueError(
                f"'{connection.name}' runs on {connection.agent_type}'s own account, so frago "
                "has nothing to write into another CLI's configuration. It can be bound to the "
                "worker role, or started directly as your own agent."
            )
        if connection.kind == KIND_OFFICIAL:
            deactivate_profile()
        else:
            activate_profile(connection.id, targets)
        return connection

    from frago.init.profile_targets import can_apply_to

    with locked_file(PROFILES_PATH, exclusive=True):
        store = load_profiles(raise_on_error=True)
        store.worker_profile_id = None if connection.kind == KIND_OFFICIAL else connection.id
        store.worker_harness_profiles["claude"] = (
            "follow" if connection.kind == KIND_OFFICIAL else connection.id
        )
        store.worker_harness_profiles["coreagent"] = (
            connection.id
            if connection.kind == KIND_ENDPOINT and can_apply_to(connection, "coreagent")
            else "follow"
        )
        save_profiles(store)
    return connection


def bind_role_profile(
    role: str, profile_id: str | None = None, targets: Sequence[str] | None = None
) -> APIProfile | None:
    """Bind or unbind a role to a connection profile."""
    return bind_role(role, profile_id or "", targets)


def get_role_bindings() -> list[dict[str, Any]]:
    """Return the current binding entries for every role in ``ROLES``."""
    store = load_profiles()
    return [
        {
            "role": role,
            "profile_id": role_binding_id(role),
            "connection": role_view(role),
            "targets": list(store.active_targets) if role == MAIN_ROLE else [],
        }
        for role in ROLES
    ]


def _bind_frago_core_role(role: str, profile_id: str) -> APIProfile | None:
    with locked_file(PROFILES_PATH, exclusive=True):
        store = load_profiles(raise_on_error=True)
        field = _FRAGO_CORE_FIELDS[role]
        if not profile_id or profile_id == OFFICIAL_ID:
            setattr(store, field, None)
            if role == COREAGENT_ROLE:
                store.harness_profiles["coreagent"] = OFFICIAL_ID
            save_profiles(store)
            return None
        connection = next((p for p in store.profiles if p.id == profile_id), None)
        if connection is None:
            raise ValueError(f"Profile not found: {profile_id}")
        if connection.kind == KIND_WORKBUDDY:
            raise ValueError(
                "WorkBuddy 借登录这条连接已下线，frago-core 读不到它的凭据。"
            )
        if connection.kind not in _FRAGO_CORE_KINDS:
            raise ValueError(
                f"'{connection.name}' runs on its own CLI's login, which frago-core cannot call. "
                "The light agent, the session observer and CoreAgent take a connection with its own key."
            )
        setattr(store, field, connection.id)
        if role == COREAGENT_ROLE:
            store.harness_profiles["coreagent"] = connection.id
        save_profiles(store)
        return connection


def create_profile_from_current(name: str) -> APIProfile | None:
    """Create a profile from the current ~/.claude/settings.json configuration.

    Args:
        name: Name for the new profile.

    Returns:
        The created APIProfile, or None if no custom config is active.
    """
    from frago.init.configurator import (
        _infer_endpoint_type_from_url,
        load_claude_settings,
    )

    settings = load_claude_settings()
    env = settings.get("env", {})
    # Bearer-style endpoints (Tencent, OpenRouter) keep the credential in
    # ANTHROPIC_AUTH_TOKEN and blank out ANTHROPIC_API_KEY. Reading only the
    # latter reported "no custom configuration found" to users who were, at
    # that very moment, running on one.
    api_key = env.get("ANTHROPIC_API_KEY") or env.get("ANTHROPIC_AUTH_TOKEN") or ""

    if not api_key:
        return None

    base_url = env.get("ANTHROPIC_BASE_URL", "")
    endpoint_type = _infer_endpoint_type_from_url(base_url)

    # A window the person (or an earlier frago) already wrote into Claude Code
    # belongs to this connection too. An unparseable or out-of-range value is
    # dropped rather than carried into the other two CLIs' configs.
    raw_window = env.get("CLAUDE_CODE_MAX_CONTEXT_TOKENS") or env.get(
        "CLAUDE_CODE_AUTO_COMPACT_WINDOW"
    )
    try:
        context_window = int(raw_window) if raw_window else None
    except (TypeError, ValueError):
        context_window = None
    if context_window is not None and not (
        CONTEXT_WINDOW_MIN <= context_window <= CONTEXT_WINDOW_MAX
    ):
        context_window = None

    profile = APIProfile(
        name=name,
        endpoint_type=endpoint_type,
        api_key=api_key,
        url=base_url if endpoint_type == "custom" else None,
        default_model=env.get("ANTHROPIC_MODEL"),
        sonnet_model=env.get("ANTHROPIC_DEFAULT_SONNET_MODEL"),
        haiku_model=env.get("ANTHROPIC_DEFAULT_HAIKU_MODEL"),
        context_window=context_window,
    )

    store = load_profiles()
    store.profiles.append(profile)
    # Mark this profile as active since it matches current config. The config it
    # was read from is Claude Code's, so that is the one target it is active on
    # — claiming any other CLI here would be claiming a file frago never wrote.
    store.active_profile_id = profile.id
    store.active_targets = list(DEFAULT_TARGETS)
    save_profiles(store)

    return profile
