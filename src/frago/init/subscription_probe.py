"""Read-only official subscription probe for all 5 Frago agent harnesses.

Implements the iron rule:
  "If the harness CLI's own read-only command confirms an active official
   subscription, it is ``subscribed``; otherwise it is NOT subscribed."

Key invariants:
- Strictly read-only: NEVER runs login/logout or mutates any CLI config file.
- Clean environment isolation: strips third-party API override variables
  (``ANTHROPIC_*``, ``OPENAI_*``, ``OPENCODE_*``, ``GEMINI_API_KEY``,
  ``GOOGLE_API_KEY``, ``FRAGO_PROFILE*``) before spawning probe commands so
  external API profiles never mask or spoof official subscriptions.
- Per-harness isolation: a timeout or crash on one harness never aborts or
  delays probing of the other harnesses.
- Enforces the Gate 3 ``probe_harness_subscription`` ontological contract.
"""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import time
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import UTC, datetime
from typing import Any

from frago.init.profile_targets import DISPLAY_NAMES
from frago.ontology.contracts import ontological_action
from frago.ontology.projectors import (
    AGENT_CAPABILITY_MATRIX,
    CAPABILITY_UNSUPPORTED,
    derive_harness_binding_mode,
    supports_native_login,
)
from frago.ontology.runtime import build_probe_harness_subscription_contract

logger = logging.getLogger(__name__)

# Exact keys stripped from probe subprocess environments.
CLEAN_ENV_STRIP_KEYS: frozenset[str] = frozenset(
    {
        "ANTHROPIC_BASE_URL",
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "ANTHROPIC_MODEL",
        "ANTHROPIC_DEFAULT_SONNET_MODEL",
        "ANTHROPIC_DEFAULT_HAIKU_MODEL",
        "ANTHROPIC_DEFAULT_OPUS_MODEL",
        "OPENAI_BASE_URL",
        "OPENAI_API_KEY",
        "OPENAI_ORG_ID",
        "OPENAI_MODEL",
        "OPENCODE_API_KEY",
        "OPENCODE_MODEL",
        "OPENCODE_CONFIG_CONTENT",
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "ANTIGRAVITY_API_KEY",
    }
)

CLEAN_ENV_STRIP_PREFIXES: tuple[str, ...] = ("FRAGO_PROFILE",)

# Per-harness probe timeouts (ms). Note: agy empirically requires ~8.5-9.6s.
HARNESS_PROBE_TIMEOUT_MS: dict[str, int] = {
    "claude": 5_000,
    "agy": 20_000,
    "codex": 5_000,
    "opencode": 8_000,
    "coreagent": 2_000,
}

_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_CODEX_OFFICIAL_RE = re.compile(
    r"logged\s+in\s+using\s+(?:chatgpt|oauth|subscription)", re.IGNORECASE
)
_CODEX_API_KEY_RE = re.compile(
    r"logged\s+in\s+using\s+an?\s+api\s+key", re.IGNORECASE
)
_UNAUTH_HINTS = (
    "not logged in",
    "unauthenticated",
    "login required",
    "please log in",
    "sign in required",
    "no active session",
)
_OPENCODE_SUB_TYPES = ("oauth", "subscription", "plan", "chatgpt", "claude", "zen")


def build_clean_probe_env(base_env: Mapping[str, str] | None = None) -> dict[str, str]:
    """Return an environment dict with third-party API override variables stripped."""
    source = os.environ if base_env is None else base_env
    cleaned: dict[str, str] = {}
    for k, v in source.items():
        if k in CLEAN_ENV_STRIP_KEYS:
            continue
        if any(k.startswith(prefix) for prefix in CLEAN_ENV_STRIP_PREFIXES):
            continue
        cleaned[k] = v
    return cleaned


def is_clean_probe_env(env: Mapping[str, str]) -> bool:
    """Verify no stripped third-party API or FRAGO_PROFILE* variables exist in ``env``."""
    for k in env:
        if k in CLEAN_ENV_STRIP_KEYS:
            return False
        if any(k.startswith(prefix) for prefix in CLEAN_ENV_STRIP_PREFIXES):
            return False
    return True


def sanitize_diagnostic_note(raw: str | None, *, max_len: int = 200) -> str | None:
    """Redact secrets and raw emails from a diagnostic string and truncate to ``max_len``."""
    if not raw:
        return None
    text = str(raw).strip()
    if not text:
        return None
    try:
        from frago.session.ask import redact_secrets

        text = redact_secrets(text)
    except Exception:
        pass
    text = _EMAIL_RE.sub("[redacted-email]", text)
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > max_len:
        text = text[: max_len - 1].rstrip() + "…"
    return text or None


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _locate_harness(agent_type: str) -> str | None:
    if agent_type == "coreagent":
        from frago.init.agent_core import kernel_installed

        if not kernel_installed():
            return None
        from frago.init.hook_binary import get_binary_name, get_hook_deploy_path

        return str(get_hook_deploy_path() / get_binary_name())
    from frago.compat import find_agent_cli

    return find_agent_cli(agent_type)


def _run_probe_subprocess(
    cmd: Sequence[str],
    *,
    env: Mapping[str, str],
    timeout_ms: int,
) -> tuple[int | None, str, str, int, bool]:
    """Run a read-only probe subprocess.

    Returns ``(exit_code, stdout, stderr, latency_ms, timed_out)``.
    """
    started = time.monotonic()
    try:
        proc = subprocess.run(
            list(cmd),
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            env=dict(env),
            timeout=max(timeout_ms / 1000.0, 0.5),
            check=False,
        )
        latency_ms = int((time.monotonic() - started) * 1000)
        return proc.returncode, proc.stdout or "", proc.stderr or "", latency_ms, False
    except subprocess.TimeoutExpired:
        latency_ms = int((time.monotonic() - started) * 1000)
        return None, "", "", latency_ms, True
    except OSError as exc:
        latency_ms = int((time.monotonic() - started) * 1000)
        return -1, "", str(exc), latency_ms, False


def _parse_iso_datetime(raw: Any) -> datetime | None:
    if not raw or not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt
    except ValueError:
        return None


def _is_expired(expires_at: Any, *, now_utc: datetime | None = None) -> bool:
    dt = _parse_iso_datetime(expires_at)
    if dt is None:
        return False
    ref = now_utc if now_utc is not None else datetime.now(UTC)
    return dt <= ref


def _parse_claude_status(
    exit_code: int | None,
    stdout: str,
    stderr: str,
    *,
    now_utc: datetime | None = None,
) -> tuple[str, str, str | None]:
    """Parse ``claude auth status --json`` output into ``(status, account_summary, note)``."""
    raw = (stdout or "").strip()
    if not raw:
        combined = (stderr or "").strip()
        if exit_code != 0 and any(h in combined.lower() for h in _UNAUTH_HINTS):
            return "unsubscribed", "未查到官方订阅", None
        return "probe_error", "探测返回空输出", sanitize_diagnostic_note(combined or "empty stdout")

    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        if any(h in (raw + " " + stderr).lower() for h in _UNAUTH_HINTS):
            return "unsubscribed", "未查到官方订阅", None
        return "probe_error", "无法解析探测输出", sanitize_diagnostic_note(f"non-JSON output: {raw[:120]}")

    if not isinstance(data, dict):
        return "probe_error", "无法解析探测输出", "unexpected non-object JSON payload"

    logged_in = data.get("loggedIn") is True
    auth_method = str(data.get("authMethod") or "").strip().lower()
    api_provider = str(data.get("apiProvider") or "").strip()

    if logged_in and auth_method in ("oauth_token", "claude.ai", "oauth") and api_provider == "firstParty":
        if _is_expired(data.get("loginExpiresAt"), now_utc=now_utc):
            return "unsubscribed", "官方订阅登录已过期", "token_expired"
        if exit_code != 0:
            return "probe_error", "登录状态异常", sanitize_diagnostic_note(stderr or f"exit_code={exit_code}")
        return "subscribed", "官方 OAuth 一方订阅已生效", None

    if logged_in and auth_method == "api_key":
        return (
            "api_key_only",
            "仅 API Key 鉴权（未查得 Claude 官方订阅）",
            "claude auth status 返回 api_key 登录态，不计入官方原版订阅",
        )

    if not logged_in or exit_code != 0:
        return "unsubscribed", "未查到 Claude 官方订阅", sanitize_diagnostic_note(stderr)

    return (
        "unsubscribed",
        "未查到 Claude 官方一方订阅",
        sanitize_diagnostic_note(f"authMethod={auth_method or 'unknown'}, apiProvider={api_provider or 'unknown'}"),
    )


def _parse_agy_usage(
    exit_code: int | None,
    stdout: str,
    stderr: str,
) -> tuple[str, str, list[dict[str, Any]], str | None]:
    """Parse ``agy usage --json`` output into ``(status, summary, quota_groups, note)``."""
    raw = (stdout or "").strip()
    combined_lower = f"{raw}\n{stderr}".lower()

    if not raw:
        if any(h in combined_lower for h in _UNAUTH_HINTS):
            return "unsubscribed", "未查到 Antigravity 官方订阅", [], None
        return "probe_error", "探测返回空输出", [], sanitize_diagnostic_note(stderr or "empty stdout")

    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        if any(h in combined_lower for h in _UNAUTH_HINTS):
            return "unsubscribed", "未查到 Antigravity 官方订阅", [], None
        return "probe_error", "无法解析探测输出", [], sanitize_diagnostic_note(f"non-JSON output: {raw[:120]}")

    if not isinstance(data, dict):
        return "probe_error", "无法解析探测输出", [], "unexpected non-object JSON payload"

    status_field = str(data.get("status") or "").strip().upper()
    cmd_data = data.get("command")
    groups_raw: list[Any] = []
    if isinstance(cmd_data, dict):
        inner = cmd_data.get("data")
        if isinstance(inner, dict) and isinstance(inner.get("groups"), list):
            groups_raw = inner["groups"]
    elif isinstance(data.get("groups"), list):
        groups_raw = data["groups"]

    if exit_code == 0 and status_field == "SUCCESS" and len(groups_raw) > 0:
        quota_groups: list[dict[str, Any]] = []
        for grp in groups_raw:
            if not isinstance(grp, dict):
                continue
            gname = str(grp.get("name") or "Default").strip()
            buckets = grp.get("buckets") if isinstance(grp.get("buckets"), list) else []
            weekly_pct: int | None = None
            weekly_reset: str | None = None
            short_pct: int | None = None
            short_reset: str | None = None
            for b in buckets:
                if not isinstance(b, dict):
                    continue
                bid = str(b.get("id") or "").strip().lower()
                frac = b.get("remaining_fraction")
                pct = (
                    max(0, min(100, int(round(float(frac) * 100))))
                    if isinstance(frac, (int, float)) and not isinstance(frac, bool)
                    else None
                )
                reset_at = str(b.get("reset_time") or "").strip() or None
                if "weekly" in bid or "week" in bid:
                    weekly_pct = pct
                    weekly_reset = reset_at
                elif "5h" in bid or "hour" in bid or "short" in bid or "daily" in bid:
                    short_pct = pct
                    short_reset = reset_at
            quota_groups.append(
                {
                    "group_name": gname,
                    "weekly_remaining_pct": weekly_pct,
                    "weekly_reset_at": weekly_reset,
                    "short_window_remaining_pct": short_pct,
                    "short_window_reset_at": short_reset,
                }
            )
        return "subscribed", "Antigravity 官方账号已登录", quota_groups, None

    if any(h in combined_lower for h in _UNAUTH_HINTS) or status_field in ("UNAUTHENTICATED", "ERROR", "FAILED"):
        return "unsubscribed", "未查到 Antigravity 官方订阅", [], sanitize_diagnostic_note(stderr or status_field)

    return "unsubscribed", "未查到有效配额分组", [], sanitize_diagnostic_note(stderr or f"status={status_field or 'empty'}")


def _parse_agy_models(stdout: str) -> list[dict[str, str]]:
    """Parse ``agy models`` TSV/whitespace output into ``[{id, label}]``."""
    from frago.agent_driver.drivers.agy import _parse_agy_models_output

    return _parse_agy_models_output(stdout)


def _parse_codex_status(
    exit_code: int | None,
    stdout: str,
    stderr: str,
) -> tuple[str, str, str | None]:
    """Parse ``codex login status`` combining BOTH stdout and stderr."""
    combined = f"{stdout}\n{stderr}".strip()
    if _CODEX_OFFICIAL_RE.search(combined) and exit_code == 0:
        return "subscribed", "ChatGPT / Codex 官方订阅已生效", None
    if _CODEX_API_KEY_RE.search(combined):
        return (
            "api_key_only",
            "仅 API Key 鉴权（未查得 ChatGPT 官方订阅）",
            "codex login status 返回 API key 登录态，不计入官方原版订阅",
        )
    if exit_code != 0 or any(h in combined.lower() for h in _UNAUTH_HINTS):
        return "unsubscribed", "未查到 ChatGPT / Codex 官方订阅", sanitize_diagnostic_note(combined)
    if not combined:
        return "unsubscribed", "未查到 ChatGPT / Codex 官方订阅", "empty output"
    return "probe_error", "无法识别 Codex 登录态输出", sanitize_diagnostic_note(combined)


def _parse_opencode_auth_list(
    exit_code: int | None,
    stdout: str,
    stderr: str,
) -> tuple[str, str, str | None]:
    """Parse ``opencode auth list`` output distinguishing OAuth/Subscription vs API key."""
    combined = f"{stdout}\n{stderr}".strip()
    if exit_code != 0 and not stdout.strip():
        if any(h in combined.lower() for h in _UNAUTH_HINTS) or "no credentials" in combined.lower():
            return "unsubscribed", "未查到 OpenCode 官方订阅", None
        return "probe_error", "OpenCode 认证查询失败", sanitize_diagnostic_note(combined)

    has_subscription = False
    has_api_key = False
    sub_providers: list[str] = []

    for raw_line in stdout.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        # Strip box-drawing borders and table headers
        cleaned = line.strip("│|┌┐└┘├┤─═ ")
        if not cleaned:
            continue
        low = cleaned.lower()
        if low.startswith("provider") and ("type" in low or "auth" in low or "status" in low):
            continue
        if set(cleaned) <= set("-=_─═|+ "):
            continue

        # Support both pipe-separated and multi-space tabular formats
        if "|" in cleaned or "│" in cleaned:
            cols = [c.strip() for c in re.split(r"[|│]", cleaned) if c.strip()]
        else:
            cols = [c.strip() for c in re.split(r"\s{2,}", cleaned) if c.strip()]

        if len(cols) >= 2:
            provider = cols[0]
            auth_type = cols[1].lower()
            status_col = cols[2].lower() if len(cols) >= 3 else "stored"
            if "api key" in auth_type or "api_key" in auth_type or auth_type == "key":
                has_api_key = True
            elif any(tok in auth_type for tok in _OPENCODE_SUB_TYPES) and status_col in (
                "stored",
                "active",
                "valid",
                "connected",
                "ok",
            ):
                has_subscription = True
                sub_providers.append(provider)
        else:
            if "api key" in low or "api_key" in low:
                has_api_key = True
            elif ("oauth" in low or "subscription" in low) and "stored" in low:
                has_subscription = True

    if has_subscription and exit_code == 0:
        label = ", ".join(sub_providers[:3]) if sub_providers else "OAuth"
        return "subscribed", f"已查得官方/订阅凭据 ({label})", None
    if has_api_key:
        return (
            "api_key_only",
            "仅 API Key 鉴权（未查得 OpenCode 官方订阅）",
            "opencode auth list 仅含 API key 凭据，不计入官方付费订阅",
        )
    return "unsubscribed", "未查到 OpenCode 官方订阅", None


def _parse_opencode_models(stdout: str) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
    """Parse ``opencode models`` into ``(all_official_models, free_tier_models)``."""
    official: list[dict[str, str]] = []
    free_tier: list[dict[str, str]] = []
    seen_all: set[str] = set()
    seen_free: set[str] = set()
    for raw_line in stdout.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        model_id = line.split()[0].strip()
        if "/" not in model_id:
            continue
        if model_id.startswith("frago-profile/"):
            continue
        if model_id.startswith("opencode/") and (
            model_id.endswith("-free") or ":free" in model_id
        ):
            if model_id not in seen_free:
                seen_free.add(model_id)
                free_tier.append({"id": model_id, "label": model_id})
        elif model_id not in seen_all:
            seen_all.add(model_id)
            official.append({"id": model_id, "label": model_id})
    return official, free_tier


def _get_claude_official_models() -> list[dict[str, str]]:
    try:
        from frago.agent_driver.drivers.claude import _CLAUDE_NATIVE_MODELS

        return [
            {"id": str(item["id"]), "label": str(item.get("label") or item["id"])}
            for item in _CLAUDE_NATIVE_MODELS
            if item.get("id")
        ]
    except Exception:
        return [
            {"id": "opus", "label": "Claude Opus"},
            {"id": "sonnet", "label": "Claude Sonnet"},
            {"id": "haiku", "label": "Claude Haiku"},
        ]


def _get_codex_official_models() -> list[dict[str, str]]:
    try:
        from frago.init.profile_targets import list_native_models_with_source

        items, _ = list_native_models_with_source("codex", force_refresh=False)
        return [
            {"id": str(it["id"]), "label": str(it.get("label") or it["id"])}
            for it in items
            if it.get("id")
        ]
    except Exception:
        return []


_PROBE_SUBSCRIPTION_CONTRACT: Any | None = None
_COMMIT_PROBE_ACTION: Any | None = None


def _get_commit_probe_action() -> Any:
    global _PROBE_SUBSCRIPTION_CONTRACT, _COMMIT_PROBE_ACTION
    if _COMMIT_PROBE_ACTION is not None:
        return _COMMIT_PROBE_ACTION
    if _PROBE_SUBSCRIPTION_CONTRACT is None:
        _PROBE_SUBSCRIPTION_CONTRACT = build_probe_harness_subscription_contract()

    @ontological_action(_PROBE_SUBSCRIPTION_CONTRACT)
    def _impl(
        *,
        agent_kernel_id: str,
        probe_command: str,
        clean_env_verified: bool,  # noqa: ARG001 - validated by @ontological_action contract
        timeout_ms: int,  # noqa: ARG001 - validated by @ontological_action contract
        exit_code: int | None,
        parsed_state: str,
        probed_at: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        result = dict(payload)
        result["agent_type"] = agent_kernel_id
        result["probe_command"] = probe_command
        result["probe_exit_code"] = exit_code
        result["subscription_status"] = parsed_state
        result["has_official_subscription"] = parsed_state == "subscribed"
        result["probed_at"] = probed_at
        return result

    _COMMIT_PROBE_ACTION = _impl
    return _COMMIT_PROBE_ACTION


def _commit_probe_result(
    *,
    agent_kernel_id: str,
    probe_command: str,
    clean_env_verified: bool,
    timeout_ms: int,
    exit_code: int | None,
    parsed_state: str,
    probed_at: str,
    payload: dict[str, Any],
) -> dict[str, Any]:
    """Commit one harness subscription probe record under Gate 3 ontological contract."""
    return _get_commit_probe_action()(
        agent_kernel_id=agent_kernel_id,
        probe_command=probe_command,
        clean_env_verified=clean_env_verified,
        timeout_ms=timeout_ms,
        exit_code=exit_code,
        parsed_state=parsed_state,
        probed_at=probed_at,
        payload=payload,
    )


def _binding_context_for_harness(
    agent_type: str,
    store: Any | None = None,
) -> tuple[str, str]:
    """Return ``(bound_profile_id, bound_profile_name)`` for ``agent_type`` main slot."""
    try:
        from frago.init.profile_manager import (
            OFFICIAL_ID,
            get_harness_main_binding,
            load_profiles,
        )

        st = store if store is not None else load_profiles()
        bound_id = get_harness_main_binding(st, agent_type)
        if bound_id == OFFICIAL_ID:
            return OFFICIAL_ID, "Official subscription"
        for p in st.profiles:
            if p.id == bound_id:
                return p.id, p.name
        return bound_id, bound_id
    except Exception:
        return "official", "Official subscription"


def probe_single_harness(
    agent_type: str,
    *,
    base_env: Mapping[str, str] | None = None,
    timeout_ms: int | None = None,
    store: Any | None = None,
    previous_record: Mapping[str, Any] | None = None,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Probe one harness's official subscription status in an isolated clean environment."""
    from frago.init.profile_targets import active_harness_targets
    from frago.ontology.runtime import is_kernel_disabled

    norm_agent = str(agent_type or "").strip().lower()
    if is_kernel_disabled(norm_agent):
        raise ValueError(f"Harness '{agent_type}' is temporarily disabled")
    active_targets = active_harness_targets()
    if norm_agent not in active_targets:
        raise ValueError(
            f"Unknown harness '{agent_type}' (expected one of: {', '.join(active_targets)})"
        )

    eff_timeout_ms = int(
        timeout_ms
        if timeout_ms is not None
        else HARNESS_PROBE_TIMEOUT_MS.get(norm_agent, 8_000)
    )
    eff_timeout_ms = max(1_000, min(30_000, eff_timeout_ms))
    clean_env = build_clean_probe_env(base_env)
    clean_verified = is_clean_probe_env(clean_env)
    probed_at = _now_iso()

    bound_profile_id, bound_profile_name = _binding_context_for_harness(
        norm_agent, store=store
    )
    sub_cap = AGENT_CAPABILITY_MATRIX.get(norm_agent, {}).get(
        "subscription_probe", CAPABILITY_UNSUPPORTED
    )
    display_name = DISPLAY_NAMES.get(norm_agent, norm_agent)
    native_supported = supports_native_login(norm_agent)

    exe = _locate_harness(norm_agent)
    installed = exe is not None

    probe_cmd_label = ""
    exit_code: int | None = None
    latency_ms: int = 0
    parsed_state = "not_installed"
    account_summary = "本机未安装该工具"
    quota_groups: list[dict[str, Any]] = []
    official_models: list[dict[str, str]] = []
    free_tier_models: list[dict[str, str]] = []
    diagnostic_note: str | None = None

    if not installed:
        probe_cmd_label = f"{norm_agent} (not installed)"
        parsed_state = "not_installed"
        account_summary = "本机未安装该工具"
    elif norm_agent == "coreagent":
        probe_cmd_label = "frago-core --version"
        exit_code = 0
        parsed_state = "probe_unsupported"
        account_summary = "内置内核，通过 API Profile 驱动"
        diagnostic_note = "CoreAgent 为 Frago 内置内核，不具备独立官方订阅体系"
    elif norm_agent == "claude":
        probe_cmd_label = "claude auth status --json"
        exit_code, stdout, stderr, latency_ms, timed_out = _run_probe_subprocess(
            [exe, "auth", "status", "--json"],
            env=clean_env,
            timeout_ms=eff_timeout_ms,
        )
        if timed_out:
            parsed_state = "probe_timeout"
            account_summary = "探测超时（暂按无订阅处理）"
            diagnostic_note = f"claude auth status 超时（>{eff_timeout_ms}ms）"
        else:
            parsed_state, account_summary, diagnostic_note = _parse_claude_status(
                exit_code, stdout, stderr, now_utc=now_utc
            )
            if parsed_state == "subscribed":
                official_models = _get_claude_official_models()
    elif norm_agent == "agy":
        probe_cmd_label = "agy usage --json"
        exit_code, stdout, stderr, latency_ms, timed_out = _run_probe_subprocess(
            [exe, "usage", "--json"],
            env=clean_env,
            timeout_ms=eff_timeout_ms,
        )
        if timed_out:
            parsed_state = "probe_timeout"
            account_summary = "探测超时（暂按无订阅处理）"
            diagnostic_note = f"agy usage --json 超时（>{eff_timeout_ms}ms）"
        else:
            parsed_state, account_summary, quota_groups, diagnostic_note = _parse_agy_usage(
                exit_code, stdout, stderr
            )
            if parsed_state == "subscribed":
                m_rc, m_out, _, m_ms, m_to = _run_probe_subprocess(
                    [exe, "models"],
                    env=clean_env,
                    timeout_ms=eff_timeout_ms,
                )
                latency_ms += m_ms
                if not m_to and m_rc == 0 and m_out:
                    official_models = _parse_agy_models(m_out)
                if not official_models:
                    from frago.agent_driver.drivers.agy import _FALLBACK_KNOWN_MODELS

                    official_models = [{"id": m, "label": m} for m in _FALLBACK_KNOWN_MODELS]
    elif norm_agent == "codex":
        probe_cmd_label = "codex login status"
        exit_code, stdout, stderr, latency_ms, timed_out = _run_probe_subprocess(
            [exe, "login", "status"],
            env=clean_env,
            timeout_ms=eff_timeout_ms,
        )
        if timed_out:
            parsed_state = "probe_timeout"
            account_summary = "探测超时（暂按无订阅处理）"
            diagnostic_note = f"codex login status 超时（>{eff_timeout_ms}ms）"
        else:
            parsed_state, account_summary, diagnostic_note = _parse_codex_status(
                exit_code, stdout, stderr
            )
            if parsed_state == "subscribed":
                official_models = _get_codex_official_models()
    elif norm_agent == "opencode":
        probe_cmd_label = "opencode auth list"
        exit_code, stdout, stderr, latency_ms, timed_out = _run_probe_subprocess(
            [exe, "auth", "list"],
            env=clean_env,
            timeout_ms=eff_timeout_ms,
        )
        if timed_out:
            parsed_state = "probe_timeout"
            account_summary = "探测超时（暂按无订阅处理）"
            diagnostic_note = f"opencode auth list 超时（>{eff_timeout_ms}ms）"
        else:
            parsed_state, account_summary, diagnostic_note = _parse_opencode_auth_list(
                exit_code, stdout, stderr
            )
            # Also query opencode models for free-tier or subscribed official models
            m_rc, m_out, _, m_ms, m_to = _run_probe_subprocess(
                [exe, "models"],
                env=clean_env,
                timeout_ms=eff_timeout_ms,
            )
            latency_ms += m_ms
            if not m_to and m_rc == 0 and m_out:
                all_m, free_m = _parse_opencode_models(m_out)
                free_tier_models = free_m
                if parsed_state == "subscribed":
                    official_models = all_m

    binding_mode = derive_harness_binding_mode(parsed_state, bound_profile_id)
    last_verified_state: str | None = None
    last_verified_at: str | None = None
    if parsed_state in ("probe_timeout", "probe_error") and isinstance(previous_record, Mapping):
        prev_st = str(previous_record.get("subscription_status") or "").strip().lower()
        if prev_st and prev_st not in ("probe_timeout", "probe_error"):
            last_verified_state = prev_st
            last_verified_at = str(previous_record.get("probed_at") or "").strip() or None
        elif previous_record.get("last_verified_state"):
            last_verified_state = str(previous_record.get("last_verified_state"))
            last_verified_at = str(previous_record.get("last_verified_at") or "") or None

    payload: dict[str, Any] = {
        "agent_type": norm_agent,
        "display_name": display_name,
        "installed": installed,
        "supports_native_login": native_supported,
        "subscription_capability": sub_cap,
        "subscription_status": parsed_state,
        "has_official_subscription": parsed_state == "subscribed",
        "binding_mode": binding_mode,
        "bound_profile_id": bound_profile_id,
        "bound_profile_name": bound_profile_name,
        "probe_command": probe_cmd_label,
        "probe_exit_code": exit_code,
        "probe_latency_ms": latency_ms,
        "probed_at": probed_at,
        "account_summary": account_summary,
        "quota_groups": quota_groups,
        "official_models_count": len(official_models),
        "official_models": official_models,
        "official_models_sample": official_models[:6],
        "free_tier_models_count": len(free_tier_models),
        "free_tier_models": free_tier_models,
        "diagnostic_note": sanitize_diagnostic_note(diagnostic_note),
        "last_verified_state": last_verified_state,
        "last_verified_at": last_verified_at,
    }

    return _commit_probe_result(
        agent_kernel_id=norm_agent,
        probe_command=probe_cmd_label,
        clean_env_verified=clean_verified,
        timeout_ms=eff_timeout_ms,
        exit_code=exit_code,
        parsed_state=parsed_state,
        probed_at=probed_at,
        payload=payload,
    )


def probe_all_harnesses(
    harnesses: Sequence[str] | None = None,
    *,
    base_env: Mapping[str, str] | None = None,
    previous_by_agent: Mapping[str, Mapping[str, Any]] | None = None,
    store: Any | None = None,
) -> list[dict[str, Any]]:
    """Concurrently probe selected (or all active) harnesses with per-harness failure isolation."""
    from frago.init.profile_targets import active_harness_targets
    from frago.ontology.runtime import is_kernel_disabled

    active_targets = active_harness_targets()
    if harnesses:
        targets = [
            str(h).strip().lower()
            for h in harnesses
            if str(h).strip().lower() in active_targets
            and not is_kernel_disabled(str(h).strip().lower())
        ]
        # Preserve canonical display order and deduplicate
        target_set = set(targets)
        ordered = [h for h in active_targets if h in target_set]
    else:
        ordered = list(active_targets)

    if not ordered:
        return []

    if store is None:
        try:
            from frago.init.profile_manager import load_profiles

            store = load_profiles()
        except Exception:
            store = None

    results_by_agent: dict[str, dict[str, Any]] = {}
    with ThreadPoolExecutor(max_workers=min(len(ordered), 5)) as pool:
        future_map = {
            pool.submit(
                probe_single_harness,
                h,
                base_env=base_env,
                store=store,
                previous_record=(previous_by_agent or {}).get(h),
            ): h
            for h in ordered
        }
        for fut in as_completed(future_map):
            h = future_map[fut]
            try:
                results_by_agent[h] = fut.result()
            except Exception as exc:
                logger.warning("Harness subscription probe failed for %s: %s", h, exc)
                bound_id, bound_name = _binding_context_for_harness(h, store=store)
                results_by_agent[h] = {
                    "agent_type": h,
                    "display_name": DISPLAY_NAMES.get(h, h),
                    "installed": False,
                    "supports_native_login": supports_native_login(h),
                    "subscription_capability": AGENT_CAPABILITY_MATRIX.get(h, {}).get(
                        "subscription_probe", CAPABILITY_UNSUPPORTED
                    ),
                    "subscription_status": "probe_error",
                    "has_official_subscription": False,
                    "binding_mode": derive_harness_binding_mode("probe_error", bound_id),
                    "bound_profile_id": bound_id,
                    "bound_profile_name": bound_name,
                    "probe_command": f"{h} (probe error)",
                    "probe_exit_code": -1,
                    "probe_latency_ms": 0,
                    "probed_at": _now_iso(),
                    "account_summary": "探测过程发生异常（暂按无订阅处理）",
                    "quota_groups": [],
                    "official_models_count": 0,
                    "official_models": [],
                    "official_models_sample": [],
                    "free_tier_models_count": 0,
                    "free_tier_models": [],
                    "diagnostic_note": sanitize_diagnostic_note(str(exc)),
                    "last_verified_state": None,
                    "last_verified_at": None,
                }

    return [results_by_agent[h] for h in ordered if h in results_by_agent]
