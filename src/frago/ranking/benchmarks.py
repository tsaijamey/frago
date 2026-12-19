"""Model capability benchmark lookup and model-family normalization."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

BUILTIN_BENCHMARKS_PATH = (
    Path(__file__).resolve().parent.parent / "resources" / "model_benchmarks.json"
)

_AGY_TIER_TO_TOKENS: dict[str, int] = {
    "256K": 256_000,
    "512K": 512_000,
    "900K": 900_000,
}

# Ordered (pattern, canonical_family) pairs — most specific first.
_FAMILY_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"claude[-_.]?opus[-_.]?5[-_.]?5", re.I), "claude-opus-5-5"),
    (re.compile(r"claude[-_.]?sonnet[-_.]?5[-_.]?5", re.I), "claude-sonnet-5-5"),
    (re.compile(r"claude[-_.]?opus[-_.]?4[-_.]?6", re.I), "claude-opus-4-6"),
    (re.compile(r"claude[-_.]?sonnet[-_.]?4[-_.]?6", re.I), "claude-sonnet-4-6"),
    (re.compile(r"claude[-_.]?opus[-_.]?4[-_.]?5", re.I), "claude-opus-4-5"),
    (re.compile(r"claude[-_.]?sonnet[-_.]?4[-_.]?5", re.I), "claude-sonnet-4-5"),
    (re.compile(r"claude[-_.]?haiku", re.I), "claude-haiku-4-5"),
    (re.compile(r"^opus$", re.I), "claude-opus-4-6"),
    (re.compile(r"^sonnet$", re.I), "claude-sonnet-4-6"),
    (re.compile(r"^haiku$", re.I), "claude-haiku-4-5"),
    (re.compile(r"claude[-_.]?opus", re.I), "claude-opus-4-6"),
    (re.compile(r"claude[-_.]?sonnet", re.I), "claude-sonnet-4-6"),
    (re.compile(r"gemini.*neon", re.I), "gemini-4-neon"),
    (re.compile(r"gemini.*carbon", re.I), "gemini-4-carbon"),
    (re.compile(r"gemini.*helium", re.I), "gemini-4-helium"),
    (re.compile(r"gemini.*hydrogen", re.I), "gemini-4-hydrogen"),
    (re.compile(r"gemini[-_.]?2\.5[-_.]?pro", re.I), "gemini-2.5-pro"),
    (re.compile(r"gemini[-_.]?2\.5[-_.]?flash", re.I), "gemini-2.5-flash"),
    (re.compile(r"gpt[-_.]?5.*codex|codex", re.I), "gpt-5-codex"),
    (re.compile(r"gpt[-_.]?5", re.I), "gpt-5"),
    (re.compile(r"(?:^|[/:_-])o4[-_.]?mini", re.I), "o4-mini"),
    (re.compile(r"(?:^|[/:_-])o3(?:$|[/:_-])", re.I), "o3"),
    (re.compile(r"deepseek[-_.]?v?4\.1[-_.]?flash", re.I), "deepseek-v4.1-flash"),
    (re.compile(r"deepseek[-_.]?v?4", re.I), "deepseek-v4"),
    (re.compile(r"deepseek[-_.]?r1", re.I), "deepseek-r1"),
    (re.compile(r"deepseek", re.I), "deepseek-chat"),
    (re.compile(r"glm[-_.]?5\.3[-_.]?flash", re.I), "glm-5.3-flash"),
    (re.compile(r"glm[-_.]?4\.5|glm[-_.]?4", re.I), "glm-4.5"),
    (re.compile(r"minimax[-_.]?m?3\.1", re.I), "minimax-m3.1-flash"),
    (re.compile(r"minimax", re.I), "minimax-m2.5"),
    (re.compile(r"qwen.*3\.8.*max|qwen.*max", re.I), "qwen3.8-max"),
    (re.compile(r"qwen.*flash|qwen.*turbo|qwen", re.I), "qwen3.8-flash"),
    (re.compile(r"kimi[-_.]?k?3", re.I), "kimi-k3"),
    (re.compile(r"kimi", re.I), "kimi-k2"),
)

_VISION_NAME_HINTS = (
    "vision",
    "-vl",
    "_vl",
    "claude",
    "gemini",
    "gpt-4o",
    "gpt-5",
    "omni",
    "kimi-k3",
)


def load_benchmark_table(cache_path: Path | None = None) -> dict[str, dict[str, Any]]:
    """Load built-in model benchmarks merged with optional local cache overrides."""
    families: dict[str, dict[str, Any]] = {}
    try:
        raw = json.loads(BUILTIN_BENCHMARKS_PATH.read_text(encoding="utf-8"))
        if isinstance(raw, dict) and isinstance(raw.get("families"), dict):
            for k, v in raw["families"].items():
                if isinstance(v, dict):
                    families[str(k)] = dict(v)
    except Exception:
        pass

    if cache_path is not None and cache_path.is_file():
        try:
            cached = json.loads(cache_path.read_text(encoding="utf-8"))
            if isinstance(cached, dict) and isinstance(cached.get("families"), dict):
                for k, v in cached["families"].items():
                    if isinstance(v, dict):
                        families[str(k)] = {**families.get(str(k), {}), **v}
        except Exception:
            pass
    return families


def normalize_model_family(model_id: str) -> str:
    """Normalize a raw provider/harness model ID to its canonical family key."""
    raw = (model_id or "").strip()
    if not raw:
        return "unknown"
    # Strip provider prefix like "openrouter/", "deepseek/", "opencode/"
    leaf = raw.split("/")[-1]
    leaf_no_tag = leaf.split(":")[0]
    for pattern, family in _FAMILY_RULES:
        if pattern.search(leaf_no_tag) or pattern.search(raw):
            return family
    # Strip thinking-effort suffixes for fallback family naming
    cleaned = re.sub(
        r"[-_](?:xhigh|high|medium|low|thinking|fast|free)$", "", leaf_no_tag, flags=re.I
    )
    return cleaned.lower() or "unknown"


def _thinking_effort_delta(model_id: str) -> float:
    low = (model_id or "").lower()
    if "xhigh" in low or "extra-high" in low:
        return 2.0
    if re.search(r"[-_(]high(?:$|[)_ -])", low):
        return 1.0
    if re.search(r"[-_(]low(?:$|[)_ -])", low):
        return -3.0
    return 0.0


def resolve_model_benchmark(
    model_id: str,
    *,
    source_kind: str = "profile_api",
    context_window_override: int | None = None,
    agy_context_window: str | None = None,
    benchmark_table: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Resolve capability score, 4-dim breakdown, vision support, context window, and priors."""
    table = benchmark_table if benchmark_table is not None else load_benchmark_table()
    family = normalize_model_family(model_id)
    entry = table.get(family)

    delta = _thinking_effort_delta(model_id)
    low_id = (model_id or "").lower()
    is_free = ":free" in low_id or low_id.endswith("-free") or source_kind == "official_free"

    if entry is not None:
        base_cap = float(entry.get("capability_score", 78))
        cap_score = round(max(10.0, min(100.0, base_cap + delta)), 1)
        raw_bd = entry.get("capability_breakdown") or {}
        breakdown = {
            "coding": int(max(10, min(100, round(float(raw_bd.get("coding", base_cap)) + delta)))),
            "reasoning": int(max(10, min(100, round(float(raw_bd.get("reasoning", base_cap)) + delta)))),
            "tool_use": int(max(10, min(100, round(float(raw_bd.get("tool_use", base_cap)) + delta * 0.5)))),
            "long_context": int(max(10, min(100, round(float(raw_bd.get("long_context", base_cap)))))),
        }
        supports_vision = bool(entry.get("supports_vision", False))
        ctx_window = int(entry.get("context_window", 128_000))
        cost_tier = (
            "free"
            if is_free
            else ("subscription" if source_kind == "official_subscription" else str(entry.get("default_cost_tier", "low_cost_api")))
        )
        prior_ttft_ms = int(entry.get("prior_ttft_ms", 700))
        prior_tps = float(entry.get("prior_tps", 80.0))
        cap_source = "benchmark"
    else:
        # Conservative heuristic for private/new models; explicitly tagged "estimated"
        if any(tok in low_id for tok in ("opus", "pro", "max", "ultra", "large", "405b")):
            base_cap = 82.0
        elif any(tok in low_id for tok in ("mini", "nano", "lite", "small", "7b", "8b")):
            base_cap = 70.0
        else:
            base_cap = 75.0
        cap_score = round(max(10.0, min(95.0, base_cap + delta)), 1)
        ic = int(round(cap_score))
        breakdown = {
            "coding": ic,
            "reasoning": ic,
            "tool_use": max(10, ic - 2),
            "long_context": max(10, ic - 3),
        }
        supports_vision = any(h in low_id for h in _VISION_NAME_HINTS)
        ctx_window = 128_000
        cost_tier = (
            "free"
            if is_free
            else ("subscription" if source_kind == "official_subscription" else "low_cost_api")
        )
        prior_ttft_ms = 800
        prior_tps = 70.0
        cap_source = "estimated"

    if context_window_override and int(context_window_override) > 0:
        ctx_window = int(context_window_override)
    elif agy_context_window and str(agy_context_window).upper() in _AGY_TIER_TO_TOKENS:
        ctx_window = _AGY_TIER_TO_TOKENS[str(agy_context_window).upper()]

    return {
        "model_family": family,
        "capability_score": cap_score,
        "capability_source": cap_source,
        "capability_breakdown": breakdown,
        "supports_vision": supports_vision,
        "context_window": ctx_window,
        "cost_tier": cost_tier,
        "prior_ttft_ms": prior_ttft_ms,
        "prior_tps": prior_tps,
    }
