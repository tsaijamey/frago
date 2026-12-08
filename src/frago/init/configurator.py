"""
Configuration Management Module

Provides configuration loading, saving, and interactive configuration:
- Authentication method selection (official vs custom endpoint)
- Configuration persistence to ~/.frago/config.json
- Configuration summary display
- Configuration update workflow
"""

import json
from pathlib import Path
from urllib.parse import urlparse

import click

from frago.init.models import Config

# Preset endpoint configuration (for Claude Code settings.json env field)
# All vendors provide Anthropic API compatible interfaces
# Model fields: ANTHROPIC_MODEL (default), ANTHROPIC_DEFAULT_SONNET_MODEL, ANTHROPIC_DEFAULT_HAIKU_MODEL
PRESET_ENDPOINTS = {
    "deepseek": {
        "display_name": "DeepSeek (deepseek-chat)",
        "ANTHROPIC_BASE_URL": "https://api.deepseek.com/anthropic",
        "ANTHROPIC_MODEL": "deepseek-chat",
        "ANTHROPIC_DEFAULT_SONNET_MODEL": "deepseek-chat",
        "ANTHROPIC_DEFAULT_HAIKU_MODEL": "deepseek-chat",
        "API_TIMEOUT_MS": 600000,
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": 1,
    },
    "aliyun": {
        "display_name": "Aliyun Bailian (qwen3-max)",
        "ANTHROPIC_BASE_URL": "https://dashscope.aliyuncs.com/apps/anthropic",
        "ANTHROPIC_MODEL": "qwen3-max",
        "ANTHROPIC_DEFAULT_SONNET_MODEL": "qwen3-max",
        "ANTHROPIC_DEFAULT_HAIKU_MODEL": "qwen3-max",
        "API_TIMEOUT_MS": 600000,
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": 1,
    },
    "kimi": {
        "display_name": "Kimi K2 (kimi-k2-turbo-preview)",
        "ANTHROPIC_BASE_URL": "https://api.moonshot.cn/anthropic",
        "ANTHROPIC_MODEL": "kimi-k2-turbo-preview",
        "ANTHROPIC_DEFAULT_SONNET_MODEL": "kimi-k2-turbo-preview",
        "ANTHROPIC_DEFAULT_HAIKU_MODEL": "kimi-k2-turbo-preview",
        "API_TIMEOUT_MS": 600000,
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": 1,
    },
    "minimax": {
        "display_name": "MiniMax M2",
        "ANTHROPIC_BASE_URL": "https://api.minimaxi.com/anthropic",
        "ANTHROPIC_MODEL": "MiniMax-M2",
        "ANTHROPIC_DEFAULT_SONNET_MODEL": "MiniMax-M2",
        "ANTHROPIC_DEFAULT_HAIKU_MODEL": "MiniMax-M2",
        "API_TIMEOUT_MS": 3000000,
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": 1,
    },
    "tencent_maas": {
        "display_name": "Tencent Cloud MaaS (Hunyuan)",
        "auth": "auth_token",
        "ANTHROPIC_BASE_URL": "https://tokenhub.tencentmaas.com",
        "ANTHROPIC_MODEL": "Hy3-dev0630",
        "ANTHROPIC_DEFAULT_SONNET_MODEL": "Hy3-dev0630",
        "ANTHROPIC_DEFAULT_HAIKU_MODEL": "Hy3-dev0630",
        "API_TIMEOUT_MS": 600000,
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": 1,
    },
    "tencent_tokenplan": {
        "display_name": "Tencent Cloud TokenPlan (Hunyuan)",
        "auth": "auth_token",
        "ANTHROPIC_BASE_URL": "https://api.lkeap.cloud.tencent.com/plan/anthropic",
        "ANTHROPIC_MODEL": "Hy3-dev0630",
        "ANTHROPIC_DEFAULT_SONNET_MODEL": "Hy3-dev0630",
        "ANTHROPIC_DEFAULT_HAIKU_MODEL": "Hy3-dev0630",
        "API_TIMEOUT_MS": 600000,
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": 1,
    },
    # 火山方舟 Agent Plan：专属地址 + 专属密钥，官方给 Claude Code 的写法走授权头
    # （ANTHROPIC_AUTH_TOKEN）。模型名随套餐不同，ark-code-latest 是官方文档给的通用名。
    "volcengine_plan": {
        "display_name": "Volcengine Ark Agent Plan",
        "auth": "auth_token",
        "ANTHROPIC_BASE_URL": "https://ark.cn-beijing.volces.com/api/plan",
        "ANTHROPIC_MODEL": "ark-code-latest",
        "ANTHROPIC_DEFAULT_SONNET_MODEL": "ark-code-latest",
        "ANTHROPIC_DEFAULT_HAIKU_MODEL": "ark-code-latest",
        "API_TIMEOUT_MS": 600000,
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": 1,
    },
    "zhipu": {
        "display_name": "Zhipu BigModel (glm-4.5)",
        "ANTHROPIC_BASE_URL": "https://open.bigmodel.cn/api/anthropic",
        "ANTHROPIC_MODEL": "glm-4.5",
        "ANTHROPIC_DEFAULT_SONNET_MODEL": "glm-4.5",
        "ANTHROPIC_DEFAULT_HAIKU_MODEL": "glm-4.5-air",
        "API_TIMEOUT_MS": 600000,
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": 1,
    },
    "openrouter": {
        "display_name": "OpenRouter (anthropic/claude-sonnet-4)",
        "auth": "auth_token",
        "ANTHROPIC_BASE_URL": "https://openrouter.ai/api",
        "ANTHROPIC_MODEL": "anthropic/claude-sonnet-4",
        "ANTHROPIC_DEFAULT_SONNET_MODEL": "anthropic/claude-sonnet-4",
        "ANTHROPIC_DEFAULT_HAIKU_MODEL": "anthropic/claude-3.5-haiku",
        "API_TIMEOUT_MS": 600000,
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": 1,
    },
}

# 线协议。一条 profile 可以同时带几条协议通道：同一家厂商、同一把密钥，
# Anthropic 兼容的门给 Claude Code / opencode，OpenAI Responses 的门给 codex。
# 两扇门的地址不同，能用的模型也可能不同，所以通道各记各的。
PROTOCOL_ANTHROPIC = "anthropic"
PROTOCOL_RESPONSES = "responses"
PROTOCOL_GEMINI = "gemini"
CHANNEL_PROTOCOLS = (PROTOCOL_ANTHROPIC, PROTOCOL_RESPONSES, PROTOCOL_GEMINI)

# 各预设厂商 Responses 通道的默认值。只收厂商文档明写、或本机实测过的；没有把握的
# 厂商不列——列错了等于在 codex 那格上许诺一条走不通的路。
#   models 为空表示「与 Anthropic 通道同一套模型名」；非空表示这条通道只认这几个。
PRESET_RESPONSES_CHANNELS: dict[str, dict] = {
    # 截至 2026-08 DeepSeek 的 Responses 只接 flash，pro 走不了；地址是根地址，
    # 不是 Anthropic 那条 /anthropic。
    "deepseek": {
        "url": "https://api.deepseek.com",
        "models": ["deepseek-v4-flash"],
    },
    # 火山官方 Codex 接入文档：/api/plan/v3 + wire_api=responses，模型名与
    # Claude Code 那边同一套，密钥同一把。
    "volcengine_plan": {
        "url": "https://ark.cn-beijing.volces.com/api/plan/v3",
        "models": [],
    },
}

# Claude Code configuration file paths
CLAUDE_SETTINGS_PATH = Path.home() / ".claude" / "settings.json"
CLAUDE_JSON_PATH = Path.home() / ".claude.json"

# settings.json 的 env 区里归 frago 掌管的键。写之前先删这一组，再写新值。
#
# 为什么要有这份名单：env 是合并写（只增不减），换一条 profile 时新值盖上去，没提到的
# 旧键原地留下。留下的若是另一类凭据（授权头 vs 密钥头），就会出事——Claude Code 两点
# 并存时认 ANTHROPIC_AUTH_TOKEN 优先，于是从授权头档切到密钥档后，旧 token 仍被拿去当
# Bearer 发给新端点，回 401。停用（``clear_api_env_from_settings``）走的是同一份名单。
#
# 用户自己加进 env 的键不在这份名单里，写盘时一个不动。
CLAUDE_ENV_OWNED_KEYS = (
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "ANTHROPIC_BASE_URL",
    "ANTHROPIC_MODEL",
    "ANTHROPIC_DEFAULT_SONNET_MODEL",
    "ANTHROPIC_DEFAULT_HAIKU_MODEL",
    "API_TIMEOUT_MS",
    "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC",
    # The context window is part of the model configuration now. Owned like the
    # rest: activating a profile without a window has to clear the one the
    # previous profile wrote, or Claude Code keeps budgeting the old size.
    "CLAUDE_CODE_MAX_CONTEXT_TOKENS",
    "CLAUDE_CODE_AUTO_COMPACT_WINDOW",
)

# URL patterns for inferring endpoint type
ENDPOINT_URL_PATTERNS = {
    "deepseek": "api.deepseek.com",
    "aliyun": "dashscope.aliyuncs.com",
    "kimi": "api.moonshot.cn",
    "minimax": "api.minimaxi.com",
    "tencent_maas": "tokenhub.tencentmaas.com",
    "tencent_tokenplan": "api.lkeap.cloud.tencent.com",
    "volcengine_plan": "ark.cn-beijing.volces.com/api/plan",
    "zhipu": "open.bigmodel.cn",
    "openrouter": "openrouter.ai",
}

# ~/.claude.json minimal configuration (to skip official login flow)
# Reference: https://github.com/anthropics/claude-code/issues/441
CLAUDE_JSON_MINIMAL = {
    "hasCompletedOnboarding": True,
    "lastOnboardingVersion": "1.0.0",
    "isQualifiedForDataSharing": False,
}


# =============================================================================
# Phase 6: User Story 4 - Custom API Endpoint Configuration Functions
# =============================================================================


def list_endpoint_presets() -> list[dict]:
    """The preset endpoint table, in the shape a UI can render directly.

    The WebUI used to keep its own transcription of PRESET_ENDPOINTS — two of
    them, in fact — and both drifted: the Tencent endpoints were missing from
    the pickers entirely, so a user holding a Tencent key had no way to build
    that profile, and the model names shown next to each provider had gone
    stale enough to be simply wrong. The table now has one home, and anything
    that needs to show it asks here.
    """
    return [
        {
            "id": key,
            "display_name": preset["display_name"],
            "base_url": preset["ANTHROPIC_BASE_URL"],
            "default_model": preset["ANTHROPIC_MODEL"],
            "sonnet_model": preset["ANTHROPIC_DEFAULT_SONNET_MODEL"],
            "haiku_model": preset["ANTHROPIC_DEFAULT_HAIKU_MODEL"],
            # None when frago knows of no Responses door for this vendor.
            "responses_url": PRESET_RESPONSES_CHANNELS.get(key, {}).get("url"),
            "responses_models": list(PRESET_RESPONSES_CHANNELS.get(key, {}).get("models", [])),
        }
        for key, preset in PRESET_ENDPOINTS.items()
    ]


def validate_endpoint_url(url: str) -> bool:
    """
    Validate API endpoint URL format

    Args:
        url: URL to validate

    Returns:
        True if URL is valid
    """
    if not url or not isinstance(url, str):
        return False

    url = url.strip()
    if not url:
        return False

    # Must start with http:// or https://
    if not (url.startswith("http://") or url.startswith("https://")):
        return False

    # Simple format check: protocol must be followed by content
    try:
        from urllib.parse import urlparse

        parsed = urlparse(url)
        return bool(parsed.scheme and parsed.netloc)
    except Exception:
        return False


def prompt_endpoint_type() -> str:
    """
    Prompt user to select endpoint type (using interactive menu)

    Returns:
        Endpoint type: deepseek, aliyun, kimi, minimax, custom
    """
    from frago.init.ui import ask_question

    # Build options list
    options = []
    for key, config in PRESET_ENDPOINTS.items():
        options.append({
            "label": key,
            "description": config['display_name']
        })
    options.append({
        "label": "custom",
        "description": "Custom endpoint with manual URL configuration"
    })

    answer = ask_question(
        question="Which API endpoint do you want to use?",
        header="API Endpoint",
        options=options,
        default_index=0  # deepseek
    )

    return answer.lower()


def prompt_api_key(endpoint_name: str | None = None) -> str:
    """
    Prompt user to enter API Key (hidden input)

    Args:
        endpoint_name: Optional endpoint name for the prompt

    Returns:
        User's API Key input
    """
    prompt_text = "API Key"
    if endpoint_name:
        prompt_text = f"{endpoint_name} API Key"

    return click.prompt(prompt_text, hide_input=True, type=str)


def prompt_custom_endpoint_url() -> str:
    """
    Prompt user to enter custom endpoint URL (with validation)

    Returns:
        Validated URL
    """
    while True:
        url = click.prompt("API Endpoint URL", type=str)

        if validate_endpoint_url(url):
            return url

        click.echo("[X] Invalid URL format, please enter a complete HTTP/HTTPS URL")


def prompt_custom_models() -> tuple[str, str]:
    """
    Prompt user to enter custom model names (sonnet and haiku)

    Returns:
        Tuple of (sonnet_model, haiku_model)
    """
    sonnet_model = click.prompt("Main model (ANTHROPIC_MODEL)", type=str, default="gpt-4")
    haiku_model = click.prompt("Fast model (ANTHROPIC_DEFAULT_HAIKU_MODEL)", type=str, default=sonnet_model)
    return sonnet_model, haiku_model


def load_claude_settings() -> dict:
    """
    Load Claude Code settings.json

    Returns:
        Configuration dictionary, or empty dict if file doesn't exist
    """
    if not CLAUDE_SETTINGS_PATH.exists():
        return {}

    try:
        with open(CLAUDE_SETTINGS_PATH, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return {}


def save_claude_settings(settings: dict) -> None:
    """
    Save Claude Code settings.json (merge write, don't overwrite existing fields)

    合并的是**顶层**与 env 的**非掌管键**：frago 掌管的那几个 env 键
    （``CLAUDE_ENV_OWNED_KEYS``）先删再写，因为 env 只增不减，不先删就会把上一条
    profile 的另一类凭据留在文件里（切档后旧 token 盖掉新密钥，端点回 401）。用户
    自己写进 env 的其它变量、以及 hooks 等顶层字段，仍然原样不动。

    Args:
        settings: Configuration dictionary to merge
    """
    # Ensure directory exists
    CLAUDE_SETTINGS_PATH.parent.mkdir(parents=True, exist_ok=True)

    # Load existing configuration
    existing = load_claude_settings()

    # Merge env field: frago 掌管的键先删，再写新值
    if "env" in settings:
        if "env" not in existing:
            existing["env"] = {}
        for key in CLAUDE_ENV_OWNED_KEYS:
            existing["env"].pop(key, None)
        existing["env"].update(settings["env"])
        del settings["env"]

    # Merge other top-level fields
    existing.update(settings)

    # Write file
    with open(CLAUDE_SETTINGS_PATH, "w", encoding="utf-8") as f:
        json.dump(existing, f, indent=2, ensure_ascii=False)


def delete_claude_settings() -> bool:
    """
    Delete Claude Code settings.json file

    Called when user switches from custom to official mode.
    Deletes the entire config file to let Claude Code use official defaults.

    Returns:
        True if deletion succeeded or file doesn't exist, False if error
    """
    if not CLAUDE_SETTINGS_PATH.exists():
        return True

    try:
        CLAUDE_SETTINGS_PATH.unlink()
        return True
    except Exception:
        return False


def clear_api_env_from_settings() -> bool:
    """
    Clear API-related env vars from ~/.claude/settings.json

    Called when user switches from custom to official mode.
    Removes ANTHROPIC_* and related env vars while preserving other settings.

    Returns:
        True if successful, False if error
    """
    settings = load_claude_settings()
    if not settings:
        return True

    env = settings.get("env", {})
    if not env:
        return True

    # Keys to remove —— 与写入端（save_claude_settings）共用同一份名单，两边不得各存一份
    modified = False
    for key in CLAUDE_ENV_OWNED_KEYS:
        if key in env:
            del env[key]
            modified = True

    if not modified:
        return True

    # If env is now empty, remove it entirely
    if not env:
        del settings["env"]
    else:
        settings["env"] = env

    # Write back (overwrite, not merge)
    try:
        CLAUDE_SETTINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
        with open(CLAUDE_SETTINGS_PATH, "w", encoding="utf-8") as f:
            json.dump(settings, f, indent=2, ensure_ascii=False)
        return True
    except Exception:
        return False


def _mask_api_key(api_key: str) -> str:
    """
    Mask API key for display

    Args:
        api_key: Raw API key

    Returns:
        Masked API key (e.g., "sk-1****xyz")
    """
    if not api_key:
        return ""
    if len(api_key) <= 8:
        return "*" * len(api_key)
    return api_key[:4] + "****" + api_key[-4:]


def _infer_endpoint_type_from_url(base_url: str) -> str:
    """
    Infer endpoint type from URL pattern

    Args:
        base_url: ANTHROPIC_BASE_URL value

    Returns:
        Endpoint type: deepseek, aliyun, kimi, minimax, or custom
    """
    if not base_url:
        return "custom"

    for ep_type, pattern in ENDPOINT_URL_PATTERNS.items():
        if pattern in base_url:
            return ep_type
    return "custom"


def parse_api_config_from_claude_settings() -> dict | None:
    """
    Parse API configuration from ~/.claude/settings.json

    Returns:
        Dict with API config for frontend display, or None if not configured
        Keys: type, url, api_key (masked), default_model, sonnet_model, haiku_model
    """
    settings = load_claude_settings()
    env = settings.get("env", {})
    api_key = env.get("ANTHROPIC_API_KEY", "")

    if not api_key:
        return None

    base_url = env.get("ANTHROPIC_BASE_URL", "")
    endpoint_type = _infer_endpoint_type_from_url(base_url)

    return {
        "type": endpoint_type,
        "url": base_url if endpoint_type == "custom" else None,
        "api_key": _mask_api_key(api_key),
        "default_model": env.get("ANTHROPIC_MODEL"),
        "sonnet_model": env.get("ANTHROPIC_DEFAULT_SONNET_MODEL"),
        "haiku_model": env.get("ANTHROPIC_DEFAULT_HAIKU_MODEL"),
    }


def get_auth_method_from_settings() -> str:
    """
    Determine auth_method from ~/.claude/settings.json

    Returns:
        "custom" if ANTHROPIC_API_KEY is set, "official" otherwise
    """
    settings = load_claude_settings()
    env = settings.get("env", {})
    return "custom" if env.get("ANTHROPIC_API_KEY") else "official"


def check_claude_json_exists() -> bool:
    """
    Check if ~/.claude.json exists

    Returns:
        True if file exists
    """
    return CLAUDE_JSON_PATH.exists()


def load_claude_json() -> dict:
    """
    Load ~/.claude.json

    Returns:
        Configuration dictionary, or empty dict if file doesn't exist
    """
    if not CLAUDE_JSON_PATH.exists():
        return {}

    try:
        with open(CLAUDE_JSON_PATH, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return {}


def ensure_claude_json_for_custom_auth() -> bool:
    """
    Ensure ~/.claude.json exists with minimal fields required to skip official login

    Called when user selects custom API endpoint.
    If file doesn't exist, creates minimal configuration.
    If file exists but missing key fields, adds missing fields.

    Returns:
        True if file was created or modified, False if file already existed and complete
    """
    import click

    file_existed = check_claude_json_exists()
    existing = load_claude_json()
    modified = False

    # Check and add missing key fields
    for key, value in CLAUDE_JSON_MINIMAL.items():
        if key not in existing:
            existing[key] = value
            modified = True

    if modified:
        # Write file
        try:
            with open(CLAUDE_JSON_PATH, "w", encoding="utf-8") as f:
                json.dump(existing, f, indent=2, ensure_ascii=False)

            # Use ASCII compatible symbols to avoid Windows GBK encoding issues
            if not file_existed:
                click.echo("   [OK] Created ~/.claude.json (skip official login)")
            else:
                click.echo("   [OK] Updated ~/.claude.json (added missing fields)")

            return True
        except OSError as e:
            click.secho(f"   [WARN] Cannot write ~/.claude.json: {e}", fg="yellow")
            return False

    return False


AUTH_STYLE_AUTH_TOKEN = "auth_token"
AUTH_STYLE_API_KEY = "api_key"

# 自定义端点的认证方式推断表——只对不在 PRESET_ENDPOINTS 里的端点生效。
#
# 自定义端点没有预设声明可查，历史上一律按密钥头处理，撞上只认授权头的服务商就是
# 静默鉴权失败：模型零产出，一轮跑满超时。这里把「哪些自定义端点其实要授权头」变成
# 可查的结构化依据，判据只允许两类客观事实：
#   key_prefixes —— 服务商自己规定的密钥格式前缀（sk-or- 是 OpenRouter 的密钥格式）
#   hosts        —— 端点 URL 的主机名（含子域）
# NEVER 拿模型名、profile 名称之类的自然语言去猜——那是不可验证的依据。
#
# 任一依据命中即判授权头；都不命中维持默认密钥头。将来遇到新的服务商**只加数据**，
# NEVER 改判定逻辑。
CUSTOM_AUTH_STYLE_HINTS: tuple[dict, ...] = (
    {
        "provider": "openrouter",
        "auth": AUTH_STYLE_AUTH_TOKEN,
        "key_prefixes": ("sk-or-",),
        "hosts": ("openrouter.ai",),
    },
)


def _endpoint_host(url: str | None) -> str:
    """从端点 URL 里取出主机名（小写、去端口），取不到返回空串。"""
    if not url:
        return ""
    try:
        parsed = urlparse(url if "//" in url else f"//{url}")
    except ValueError:
        return ""
    return (parsed.hostname or "").lower()


def _matches_host(host: str, known: str) -> bool:
    """主机名命中：完全相等，或是该域名的子域。"""
    return host == known or host.endswith(f".{known}")


def infer_custom_auth_style(
    api_key: str | None = None, url: str | None = None
) -> str | None:
    """按密钥前缀 / 端点主机名推断自定义端点的认证方式，推不出返回 ``None``。

    依据表是 ``CUSTOM_AUTH_STYLE_HINTS``，任一依据命中即算命中。
    """
    host = _endpoint_host(url)
    for hint in CUSTOM_AUTH_STYLE_HINTS:
        if api_key and any(api_key.startswith(p) for p in hint["key_prefixes"]):
            return str(hint["auth"])
        if host and any(_matches_host(host, known) for known in hint["hosts"]):
            return str(hint["auth"])
    return None


def resolve_auth_style(
    endpoint_type: str,
    auth: str | None = None,
    api_key: str | None = None,
    url: str | None = None,
) -> str:
    """这个端点类型用哪种认证头——认证方式的唯一出处。

    两档语义：``auth_token`` 走授权头（Bearer / ANTHROPIC_AUTH_TOKEN），
    ``api_key`` 走密钥头（x-api-key / ANTHROPIC_API_KEY）。

    回退链：显式参数 → 预设自己声明的 ``auth`` 字段 → 自定义端点的结构化推断
    （``infer_custom_auth_style``，只在端点不属于 PRESET_ENDPOINTS 时参与）→ 默认密钥头。
    预设端点的判定与改造前一字不差，推断绝不介入。

    ``api_key`` / ``url`` 是推断所需的依据，不传就等于没有依据可查，行为与改造前完全
    一致（自定义端点回落到密钥头）。

    两个内核（claude 的设置写入、opencode 的 provider 注入）MUST 都从这里取，
    NEVER 各自维护第二张对照表。
    """
    if auth:
        return auth
    preset = PRESET_ENDPOINTS.get(endpoint_type)
    if preset:
        declared = preset.get("auth")
        if declared:
            return str(declared)
        return AUTH_STYLE_API_KEY
    inferred = infer_custom_auth_style(api_key, url)
    if inferred:
        return inferred
    return AUTH_STYLE_API_KEY


# Claude Code only honours CLAUDE_CODE_AUTO_COMPACT_WINDOW inside this range.
# Outside it the variable is ignored, so the window is declared alone rather
# than paired with a number the CLI would silently discard.
CLAUDE_AUTO_COMPACT_MIN = 100_000
CLAUDE_AUTO_COMPACT_MAX = 1_000_000


def build_claude_env_config(
    endpoint_type: str,
    api_key: str,
    custom_url: str = None,
    default_model: str = None,
    sonnet_model: str = None,
    haiku_model: str = None,
    auth: str = None,
    context_window: int | None = None,
) -> dict:
    """
    Build env configuration for Claude Code settings.json

    Args:
        endpoint_type: Endpoint type (deepseek, aliyun, kimi, minimax, custom)
        api_key: API Key
        custom_url: Custom URL (only needed for custom type)
        default_model: Override for ANTHROPIC_MODEL
        sonnet_model: Override for ANTHROPIC_DEFAULT_SONNET_MODEL
        haiku_model: Override for ANTHROPIC_DEFAULT_HAIKU_MODEL
        auth: Auth mechanism, "auth_token" (Bearer, ANTHROPIC_AUTH_TOKEN) or
            "api_key" (x-api-key, ANTHROPIC_API_KEY). Overrides the preset's own
            declaration; falls back to the preset's "auth" field, else "api_key".
            Tencent (MaaS/TokenPlan) and OpenRouter require "auth_token";
            DeepSeek and the other Anthropic-native presets use "api_key".
        context_window: The model's context window in tokens, when the profile
            carries one. Written as both the declared window and the
            auto-compact threshold; see the comment at the write site for why
            Claude Code needs the pair.

    Returns:
        env configuration dictionary
    """
    if endpoint_type in PRESET_ENDPOINTS:
        env = PRESET_ENDPOINTS[endpoint_type].copy()
        # Remove display_name / auth marker (config-only, not written to settings)
        env.pop("display_name", None)
        env.pop("auth", None)
    else:
        # custom type - requires model configuration
        model = default_model or "gpt-4"
        env = {
            "ANTHROPIC_BASE_URL": custom_url,
            "ANTHROPIC_MODEL": model,
            "ANTHROPIC_DEFAULT_SONNET_MODEL": sonnet_model or model,
            "ANTHROPIC_DEFAULT_HAIKU_MODEL": haiku_model or model,
            "API_TIMEOUT_MS": 600000,
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": 1,
        }

    # Override model names if explicitly provided (for preset endpoints too)
    if default_model:
        env["ANTHROPIC_MODEL"] = default_model
    if sonnet_model:
        env["ANTHROPIC_DEFAULT_SONNET_MODEL"] = sonnet_model
    if haiku_model:
        env["ANTHROPIC_DEFAULT_HAIKU_MODEL"] = haiku_model

    # A model ID Claude Code does not recognise is budgeted against its own
    # default window. CLAUDE_CODE_MAX_CONTEXT_TOKENS declares the real size,
    # and CLAUDE_CODE_AUTO_COMPACT_WINDOW moves the point where compacting
    # starts; giving only the latter leaves it capped by the assumed window,
    # so the two go together with the same number. Outside the range Claude
    # Code accepts for the compact window, declare the window alone.
    if context_window:
        env["CLAUDE_CODE_MAX_CONTEXT_TOKENS"] = context_window
        if CLAUDE_AUTO_COMPACT_MIN <= context_window <= CLAUDE_AUTO_COMPACT_MAX:
            env["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] = context_window

    # Credential goes into the header the endpoint expects. Bearer-style
    # endpoints (Tencent / OpenRouter) read ANTHROPIC_AUTH_TOKEN; x-api-key
    # endpoints (DeepSeek etc.) read ANTHROPIC_API_KEY. Set only the one in
    # use and blank the other so a stale value can't shadow it.
    # 认证方式从公共出口取。这里的 preset_auth 已被 pop 出来（不写进 settings），
    # 但语义上它就是 resolve_auth_style 会查到的那一份，故直接把 endpoint_type
    # 交给出口判定。密钥与 URL 一并交出去，好让自定义端点用得上结构化推断
    # （预设端点走不到推断那一步，判定与改造前完全一致）。
    auth_style = resolve_auth_style(endpoint_type, auth, api_key=api_key, url=custom_url)
    if auth_style == AUTH_STYLE_AUTH_TOKEN:
        env["ANTHROPIC_AUTH_TOKEN"] = api_key
        env["ANTHROPIC_API_KEY"] = ""
    else:
        env["ANTHROPIC_API_KEY"] = api_key
        # 单凭据：这一档不吃授权头，把另一类凭据**显式置空**。留着一把不用的
        # AUTH_TOKEN 会盖过刚写的密钥（claude 认 AUTH_TOKEN 优先）。
        #
        # 必须是「置空」而不是「不写」。两条落点行为不同：写进 settings.json 那条路
        # 有 ``save_claude_settings`` 先删 frago 掌管的键兜底，不给也干净；但经 tmux
        # ``-e`` 注入那条路只覆盖给到的键，不给就等于放行会话环境里已有的旧值。而
        # tmux 会话会继承 tmux 服务端那份全局环境——里面常烤着上一条 profile 的凭据
        # （谁在这台机器上起过 claude，claude 就把 settings.json 的 env 带进自己进程，
        # tmux 服务端若是从那里起来的，这份快照就留下来了）。2026-10-16 实测：全局环境
        # 里躺着 OpenRouter 的 ANTHROPIC_AUTH_TOKEN，起 DeepSeek profile 的会话时它没被
        # 覆盖，claude 优先用了它，DeepSeek 端点回 401，整轮拿不到回复。
        env["ANTHROPIC_AUTH_TOKEN"] = ""
    return env


def get_config_path() -> Path:
    """
    Get configuration file path

    Returns:
        Configuration file path (~/.frago/config.json)
    """
    return Path.home() / ".frago" / "config.json"


def config_exists() -> bool:
    """
    Check if configuration file exists

    Returns:
        True if configuration file exists
    """
    return get_config_path().exists()


# DEPRECATED: load_config and save_config have been moved to config_manager.py
# Import from frago.init.config_manager instead
# These re-exports are kept for backward compatibility but will be removed in a future version
from frago.init.config_manager import load_config, save_config  # noqa: F401, E402


def prompt_auth_method() -> str:
    """
    Prompt user to select authentication method (using AskUserQuestion interactive menu)

    Returns:
        "official" or "custom"
    """
    from frago.init.ui import ask_question

    answer = ask_question(
        question="How do you want to configure Claude Code authentication?",
        header="Authentication",
        options=[
            {
                "label": "Default",
                "description": "Keep current configuration (user manages login/API key)"
            },
            {
                "label": "Custom",
                "description": "Configure a third-party API endpoint (e.g., DeepSeek, Kimi)"
            }
        ],
        default_index=0
    )

    # Map Default -> official (internally still use official to represent no intervention)
    return "official" if answer == "Default" else "custom"


def configure_official_auth(existing_config: Config | None = None) -> Config:
    """
    Configure official authentication

    Args:
        existing_config: Existing configuration (to preserve other fields)

    Returns:
        Updated Config object
    """
    if existing_config:
        # Preserve other configuration, only update authentication-related fields
        data = existing_config.model_dump()
        data["auth_method"] = "official"
        data["api_endpoint"] = None
        # Recreate to trigger validation
        return Config(**data)
    else:
        return Config(auth_method="official")


def configure_custom_endpoint(existing_config: Config | None = None) -> Config:
    """
    Configure custom API endpoint

    Writes configuration to Claude Code's ~/.claude/settings.json env field

    Args:
        existing_config: Existing configuration (to preserve other fields)

    Returns:
        Updated Config object
    """
    click.echo("\n📡 Custom API Endpoint Configuration")
    click.echo("   Configuration will be written to ~/.claude/settings.json\n")

    # Get endpoint type
    endpoint_type = prompt_endpoint_type()

    # Get custom URL and model (only needed for custom type)
    custom_url = None
    sonnet_model = None
    haiku_model = None
    if endpoint_type == "custom":
        custom_url = prompt_custom_endpoint_url()
        sonnet_model, haiku_model = prompt_custom_models()

    # Get API Key
    api_key = prompt_api_key()

    # Build env configuration
    env_config = build_claude_env_config(
        endpoint_type=endpoint_type,
        api_key=api_key,
        custom_url=custom_url,
        sonnet_model=sonnet_model,
        haiku_model=haiku_model,
    )

    # Ensure ~/.claude.json exists (skip official login flow)
    ensure_claude_json_for_custom_auth()

    # Write Claude Code settings.json
    try:
        save_claude_settings({"env": env_config})
        click.echo(f"   [OK] Saved to {CLAUDE_SETTINGS_PATH}")

        # Display configuration summary (hide API Key)
        click.echo("\n   Config:")
        click.echo(f"   ANTHROPIC_BASE_URL: {env_config.get('ANTHROPIC_BASE_URL')}")
        click.echo(f"   ANTHROPIC_DEFAULT_SONNET_MODEL: {env_config.get('ANTHROPIC_DEFAULT_SONNET_MODEL')}")
        click.echo(f"   ANTHROPIC_DEFAULT_HAIKU_MODEL: {env_config.get('ANTHROPIC_DEFAULT_HAIKU_MODEL')}")
        click.echo("   ANTHROPIC_API_KEY: ****configured****")

    except Exception as e:
        click.echo(f"\n[ERROR] Failed to write config: {e}")
        click.echo("   Please check ~/.claude/ directory permissions")

    # Update frago configuration (only auth_method, NOT api_endpoint)
    # API config is stored in settings.json only, not in config.json
    if existing_config:
        data = existing_config.model_dump()
        data["auth_method"] = "custom"
        data["api_endpoint"] = None  # API config stored in settings.json only
        return Config(**data)
    else:
        return Config(auth_method="custom")


def display_config_summary(config: Config) -> str:
    """
    Generate configuration summary string (concise version, core information only)

    Args:
        config: Config object

    Returns:
        Formatted configuration summary string
    """
    items = []

    # Dependency information
    if config.node_version:
        items.append(("Node.js", config.node_version))
    if config.claude_code_version:
        items.append(("Claude Code", config.claude_code_version))

    # Authentication information
    if config.auth_method == "official":
        items.append(("Authentication", "User configured"))
    else:
        # Read endpoint type from settings.json (source of truth)
        api_config = parse_api_config_from_claude_settings()
        endpoint_type = api_config.get("type", "custom") if api_config else "custom"
        items.append(("Authentication", f"Frago managed ({endpoint_type})"))

    # Initialization status
    status = "Completed" if config.init_completed else "Incomplete"
    items.append(("Status", status))

    # Format output
    if not items:
        return ""

    max_key_len = max(len(k) for k, _ in items)
    lines = []
    for key, value in items:
        padded_key = key.ljust(max_key_len)
        lines.append(f"  {padded_key}  {value}")

    return "\n".join(lines)


def prompt_config_update() -> bool:
    """
    Ask user whether to update configuration

    Returns:
        True if user chooses to update
    """
    click.echo()
    return click.confirm("Update configuration?", default=False)


def select_config_items_to_update() -> list[str]:
    """
    Let user select configuration items to update

    Returns:
        List of configuration items to update
    """
    click.echo("\nAvailable configuration items:")
    click.echo("  auth     - Authentication method")
    click.echo("  endpoint - API endpoint configuration")
    click.echo("  ccr      - Claude Code Router")
    click.echo("")

    choice = click.prompt(
        "Select items to update (comma-separated)",
        type=str,
        default="auth",
    )

    return [item.strip().lower() for item in choice.split(",")]


def run_auth_configuration(existing_config: Config | None = None) -> Config:
    """
    Run authentication configuration workflow

    Args:
        existing_config: Existing configuration

    Returns:
        Configured Config object
    """
    auth_method = prompt_auth_method()

    if auth_method == "official":
        return configure_official_auth(existing_config)
    else:
        return configure_custom_endpoint(existing_config)


def warn_auth_switch(current_method: str, new_method: str) -> bool:
    """
    Authentication method switch warning

    Args:
        current_method: Current authentication method
        new_method: New authentication method

    Returns:
        True if user confirms the switch
    """
    if current_method == new_method:
        return True

    if current_method == "custom" and new_method == "official":
        click.echo("\n[!]  Warning: Switching to official authentication will clear existing API endpoint configuration")
    elif current_method == "official" and new_method == "custom":
        click.echo("\n[!]  Warning: Switching to custom endpoint requires providing an API Key")

    return click.confirm("Confirm switch?", default=True)


# =============================================================================
# Phase 8: User Story 6 - Configuration Persistence and Summary Report
# =============================================================================


def format_final_summary(config: Config) -> str:
    """
    Generate final configuration summary (displayed when initialization completes)

    Args:
        config: Config object

    Returns:
        Formatted final summary string
    """
    lines = ["", "🎉 Frago initialization completed!", ""]
    lines.append("=" * 40)
    lines.append("")

    # Dependency information
    lines.append("📦 Installed components:")
    if config.node_version:
        lines.append(f"   - Node.js: {config.node_version}")
    if config.claude_code_version:
        lines.append(f"   - Claude Code: {config.claude_code_version}")

    lines.append("")

    # Authentication information
    lines.append("🔐 Authentication configuration:")
    if config.auth_method == "official":
        lines.append("   - Method: User configured")
    else:
        lines.append("   - Method: Frago configured API endpoint")
        # Read API config from settings.json (source of truth)
        api_config = parse_api_config_from_claude_settings()
        if api_config:
            lines.append(f"   - Endpoint: {api_config.get('type', 'custom')}")
            if api_config.get("url"):
                lines.append(f"   - URL: {api_config['url']}")
            lines.append("   - API Key: ****configured****")

    # CCR status
    if config.ccr_enabled:
        lines.append("")
        lines.append("🔄 Claude Code Router: Enabled")

    lines.append("")
    lines.append("=" * 40)

    return "\n".join(lines)


def suggest_next_steps(config: Config) -> list[str]:
    """
    Generate next step suggestions based on configuration

    Args:
        config: Config object

    Returns:
        List of suggestions
    """
    steps = []

    if config.auth_method == "official":
        steps.append("If not logged in, run `claude` command to complete Claude Code login")
        steps.append("Use `frago recipe list` to view available automation recipes")
    else:
        steps.append("Use `frago recipe list` to view available automation recipes")
        steps.append("Run `frago recipe run <name>` to execute a recipe")

    steps.append("View documentation: https://github.com/tsaijamey/frago")

    return steps


def display_next_steps(config: Config) -> str:
    """
    Display next step suggestions

    Args:
        config: Config object

    Returns:
        Formatted suggestion string
    """
    steps = suggest_next_steps(config)

    lines = ["", "📋 Next steps:"]
    for i, step in enumerate(steps, 1):
        lines.append(f"   {i}. {step}")
    lines.append("")

    return "\n".join(lines)
