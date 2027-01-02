"""Ontology-driven channel rendering capability & delivery format policy loader.

Single authoritative source of truth: ``src/frago/ontology/frago.json``
(``ChannelRenderingCapability`` + ``ChannelDeliveryFormatPolicy`` +
``DeliverySurfaceState``). Never hardcode divergent thresholds or channel
enums in callers — always resolve through this module.

Also provides a strictly READ-ONLY diagnostic helper for ``~/.frago/hook-rules.json``
(C4 guardrail: NEVER silently mutate ``source=userdir`` rules; only inspect and
produce an exact unified diff for human confirmation).
"""

from __future__ import annotations

import copy
import difflib
import json
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

from frago.ontology.introspection import OntologyIntrospector, load_ontology_schema

FRAGO_HOME = Path.home() / ".frago"
DEFAULT_CONFIG_FILE = FRAGO_HOME / "config.json"
DEFAULT_USER_HOOK_RULES_FILE = FRAGO_HOME / "hook-rules.json"

# Frozen C2 enum tuples (authoritatively validated against frago.json at load time)
RENDER_MODE_VALUES: tuple[str, ...] = ("auto", "card", "post", "text")
ACTUAL_RENDER_FORMAT_VALUES: tuple[str, ...] = (
    "card_v2",
    "rich_post",
    "plain_text",
    "decision_card",
    "file",
    "image",
)
FALLBACK_CHAIN: tuple[str, ...] = ("card_v2", "rich_post", "plain_text")

# Frozen C2 revision (PM-RELEASE-20261227-FEISHU-COLLAPSE-FIX) fallback defaults
# (authoritatively loaded from frago.json ChannelDeliveryFormatPolicy.auto_collapse_policy)
DEFAULT_AUTO_COLLAPSE_TRIGGERS: tuple[str, ...] = (
    "detail_heading_keyword",
    "long_non_mermaid_code_block",
    "scrubbed_local_references",
    "explicit_collapsible_sections",
)
DEFAULT_COLLAPSIBLE_DETAIL_HEADING_KEYWORDS: tuple[str, ...] = (
    "细节",
    "附录",
    "原始日志",
    "参考文件",
    "技术细节",
    "排查过程",
    "排查细节",
    "完整日志",
    "详细日志",
    "details",
    "appendix",
    "raw log",
    "references",
)
DEFAULT_TRAILING_INTERACTIVE_CUE_PHRASES: tuple[str, ...] = (
    "您看",
    "你看",
    "是否",
    "需要我",
    "要不要",
    "请确认",
    "下一步",
    "直接告诉我",
    "请告诉我",
    "请回复",
    "回复",
    "请选择",
    "请选",
    "请拍板",
    "请指示",
    "请告知",
    "您觉得",
    "你觉得",
    "方便吗",
    "可以吗",
    "行吗",
    "好吗",
    "同意吗",
    "确认一下",
    "选 A",
    "选 B",
    "选A",
    "选B",
)


@dataclass(frozen=True)
class ChannelRenderingCapabilitySpec:
    """Typed projection of ``ChannelRenderingCapability`` from ``frago.json``."""

    channel_family: str
    supported_formats: tuple[str, ...]
    optional_dynamic_formats: tuple[str, ...]
    supports_file_uri: bool
    supports_gfm_footnotes: bool
    supports_webui_app_cards: bool
    supports_wide_markdown_table: bool
    min_native_table_cols: int
    max_native_table_cols: int
    max_native_table_rows: int
    max_tables_per_card: int
    max_card_bytes: int
    card_overflow_bytes: int
    short_text_max_chars: int
    short_text_max_lines: int
    auto_collapse_secondary_sections: bool
    collapsible_min_chars: int
    collapsible_code_min_lines: int
    collapsible_title_max_chars: int
    comfortable_read_chars: int
    overflow_summary_max_chars: int
    cloud_doc_capability: str
    default_card_theme: str
    allowed_card_themes: tuple[str, ...]
    decision_card_auto_supersede_on_new_message: bool = False
    decision_card_width_mode: str = "fill"
    decision_button_width: str = "fill"
    decision_button_max_display_units: int = 32
    supports_native_countdown: bool = False
    supports_local_datetime_tag: bool = False
    countdown_patch_milestones_seconds: tuple[int, ...] = (60, 30, 10)
    countdown_patch_min_interval_seconds: int = 10
    multi_item_doc_min_items: int = 3
    multi_item_doc_min_decisions: int = 2
    supports_docx_checkbox_readback: bool = False
    supports_docx_highlight_readback: bool = False
    supports_docx_comment_readback: bool = False
    supports_block_level_author_identity: bool = False
    supported_reply_styles: tuple[str, ...] = ("card", "chat")
    default_reply_style: str = "card"

    @property
    def supports_card_v2(self) -> bool:
        return "card_v2" in self.supported_formats

    @property
    def supports_rich_post(self) -> bool:
        return "rich_post" in self.supported_formats

    @property
    def supports_inline_image(self) -> bool:
        return "inline_image" in self.supported_formats

    @property
    def supports_interactive_decision_card(self) -> bool:
        return "interactive_decision_card" in self.supported_formats

    @property
    def supports_interactive_decision_doc(self) -> bool:
        return "interactive_decision_doc" in self.optional_dynamic_formats


@dataclass(frozen=True)
class ChannelDeliveryFormatPolicySpec:
    """Typed projection of ``ChannelDeliveryFormatPolicy`` from ``frago.json``."""

    render_mode_enum: tuple[str, ...]
    actual_render_format_enum: tuple[str, ...]
    fallback_chain: tuple[str, ...]
    local_path_policy: str
    overflow_primary: str
    overflow_fallback_order: tuple[str, ...]
    external_channel_suppresses_surface: str
    origin_env: str
    channel_env: str
    surface_env: str
    reply_style_env: str = "FRAGO_REPLY_STYLE"
    reply_style_enum: tuple[str, ...] = ("card", "chat")
    chat_bubble_min_chunks: int = 2
    chat_bubble_max_chunks: int = 4
    chat_bubble_target_max_chars: int = 240
    chat_bubble_delay_min_seconds: float = 0.3
    chat_bubble_delay_max_seconds: float = 0.6
    chat_bubble_default_delay_seconds: float = 0.4
    collapse_secondary_sections_by_length: bool = False
    auto_collapse_allowed_triggers: tuple[str, ...] = DEFAULT_AUTO_COLLAPSE_TRIGGERS
    collapsible_detail_heading_keywords: tuple[str, ...] = (
        DEFAULT_COLLAPSIBLE_DETAIL_HEADING_KEYWORDS
    )
    collapsible_exclude_mermaid: bool = True
    trailing_interaction_guard_enabled: bool = True
    trailing_close_on_horizontal_rule: bool = True
    trailing_strip_interactive_paragraphs: bool = True
    trailing_drop_empty_panel: bool = True
    trailing_interactive_cue_phrases: tuple[str, ...] = (
        DEFAULT_TRAILING_INTERACTIVE_CUE_PHRASES
    )
    multi_item_doc_enabled: bool = True
    multi_item_doc_min_items: int = 3
    multi_item_doc_min_decisions: int = 2
    multi_item_doc_group_default_permission: str = "edit"
    multi_item_doc_group_irreversible_requires_strong_auth: bool = True
    multi_item_doc_group_doc_checkbox_grants_human_receipt: bool = False
    multi_item_doc_degrade_levels: tuple[str, ...] = (
        "L1_full_interactive",
        "L2_readonly_chat_reply",
        "L3_attachment_fallback",
    )
    group_context_enabled_channels: tuple[str, ...] = ("feishu",)
    group_inject_sender_identity: bool = True
    group_inject_roster: bool = True
    group_roster_placement: str = "batch_top_dedup_by_chat"
    group_roster_max_entries: int = 50
    group_roster_cache_ttl_seconds: float = 600.0
    group_roster_miss_ttl_seconds: float = 300.0
    group_roster_max_pages: int = 5
    group_require_at_sender: bool = True
    p2p_require_at_sender: bool = False
    group_degrade_without_permission: str = "id_only"
    group_ignore_app_sender_inbound: bool = True

    def group_context_enabled_for(self, channel: str | None) -> bool:
        """Return True iff group speaker/roster injection is enabled for ``channel``."""
        return normalize_channel_family(channel) in self.group_context_enabled_channels


@dataclass(frozen=True)
class ChannelPolicyBundle:
    """Combined capability + normative delivery policy for a channel family."""

    channel_family: str
    capability: ChannelRenderingCapabilitySpec
    format_policy: ChannelDeliveryFormatPolicySpec


def normalize_channel_family(channel: str | None) -> str:
    """Normalize a concrete channel identifier (e.g. ``feishu:cli_xxx``) to family name."""
    raw = (channel or "").strip().lower()
    if not raw:
        return "default"
    base = raw.split(":", 1)[0].strip()
    if base in {"feishu", "lark"} or base.startswith("feishu"):
        return "feishu"
    if base in {"webui", "web", "workbench"}:
        return "webui"
    return base or "default"


@lru_cache(maxsize=4)
def _load_ontology_channel_specs() -> tuple[dict[str, Any], dict[str, Any]]:
    schema = load_ontology_schema(include_user_overlay=False)
    introspector = OntologyIntrospector(schema)
    cap_cls = introspector.get_domain_class("ChannelRenderingCapability")
    pol_cls = introspector.get_domain_class("ChannelDeliveryFormatPolicy")
    if cap_cls is None:
        raise RuntimeError(
            "Ontology schema missing required class 'ChannelRenderingCapability'."
        )
    if pol_cls is None:
        raise RuntimeError(
            "Ontology schema missing required class 'ChannelDeliveryFormatPolicy'."
        )
    return cap_cls, pol_cls


def clear_channel_policy_cache() -> None:
    """Clear cached ontology specs (for tests)."""
    _load_ontology_channel_specs.cache_clear()


def _parse_capability(family: str, raw: dict[str, Any]) -> ChannelRenderingCapabilitySpec:
    return ChannelRenderingCapabilitySpec(
        channel_family=family,
        supported_formats=tuple(str(x) for x in (raw.get("supported_formats") or ())),
        optional_dynamic_formats=tuple(
            str(x) for x in (raw.get("optional_dynamic_formats") or ())
        ),
        supports_file_uri=bool(raw.get("supports_file_uri", False)),
        supports_gfm_footnotes=bool(raw.get("supports_gfm_footnotes", False)),
        supports_webui_app_cards=bool(raw.get("supports_webui_app_cards", False)),
        supports_wide_markdown_table=bool(raw.get("supports_wide_markdown_table", False)),
        min_native_table_cols=int(raw.get("min_native_table_cols", 2)),
        max_native_table_cols=int(raw.get("max_native_table_cols", 3)),
        max_native_table_rows=int(raw.get("max_native_table_rows", 12)),
        max_tables_per_card=int(raw.get("max_tables_per_card", 5)),
        max_card_bytes=int(raw.get("max_card_bytes", 28000)),
        card_overflow_bytes=int(raw.get("card_overflow_bytes", 26000)),
        short_text_max_chars=int(raw.get("short_text_max_chars", 120)),
        short_text_max_lines=int(raw.get("short_text_max_lines", 2)),
        auto_collapse_secondary_sections=bool(
            raw.get("auto_collapse_secondary_sections", False)
        ),
        collapsible_min_chars=int(raw.get("collapsible_min_chars", 0)),
        collapsible_code_min_lines=int(raw.get("collapsible_code_min_lines", 20)),
        collapsible_title_max_chars=int(raw.get("collapsible_title_max_chars", 12)),
        comfortable_read_chars=int(raw.get("comfortable_read_chars", 1800)),
        overflow_summary_max_chars=int(raw.get("overflow_summary_max_chars", 600)),
        cloud_doc_capability=str(raw.get("cloud_doc_capability", "none")),
        default_card_theme=str(raw.get("default_card_theme", "wathet")),
        allowed_card_themes=tuple(
            str(x) for x in (raw.get("allowed_card_themes") or ("wathet",))
        ),
        decision_card_auto_supersede_on_new_message=bool(
            raw.get("decision_card_auto_supersede_on_new_message", family == "webui")
        ),
        decision_card_width_mode=str(raw.get("decision_card_width_mode", "fill")),
        decision_button_width=str(raw.get("decision_button_width", "fill")),
        decision_button_max_display_units=int(
            raw.get("decision_button_max_display_units", 32)
        ),
        supports_native_countdown=bool(raw.get("supports_native_countdown", False)),
        supports_local_datetime_tag=bool(raw.get("supports_local_datetime_tag", False)),
        countdown_patch_milestones_seconds=tuple(
            int(x) for x in (raw.get("countdown_patch_milestones_seconds") or (60, 30, 10))
        ),
        countdown_patch_min_interval_seconds=int(
            raw.get("countdown_patch_min_interval_seconds", 10)
        ),
        multi_item_doc_min_items=int(raw.get("multi_item_doc_min_items", 3 if family == "feishu" else 0)),
        multi_item_doc_min_decisions=int(raw.get("multi_item_doc_min_decisions", 2 if family == "feishu" else 0)),
        supports_docx_checkbox_readback=bool(raw.get("supports_docx_checkbox_readback", False)),
        supports_docx_highlight_readback=bool(raw.get("supports_docx_highlight_readback", False)),
        supports_docx_comment_readback=bool(raw.get("supports_docx_comment_readback", False)),
        supports_block_level_author_identity=bool(raw.get("supports_block_level_author_identity", False)),
        supported_reply_styles=tuple(
            str(x) for x in (raw.get("supported_reply_styles") or ("card", "chat"))
        ),
        default_reply_style=str(raw.get("default_reply_style") or "card"),
    )


def _parse_format_policy(pol_cls: dict[str, Any]) -> ChannelDeliveryFormatPolicySpec:
    overflow = pol_cls.get("overflow_policy") or {}
    gating = pol_cls.get("surface_rule_gating") or {}
    collapse = pol_cls.get("auto_collapse_policy") or {}
    trailing = collapse.get("trailing_interaction_guard") or {}
    multi_doc = pol_cls.get("multi_item_decision_doc_policy") or {}
    style_pol = pol_cls.get("reply_style_policy") or {}
    group_ctx = pol_cls.get("group_context_policy") or {}
    return ChannelDeliveryFormatPolicySpec(
        render_mode_enum=tuple(str(x) for x in (pol_cls.get("render_mode_enum") or RENDER_MODE_VALUES)),
        actual_render_format_enum=tuple(
            str(x)
            for x in (pol_cls.get("actual_render_format_enum") or ACTUAL_RENDER_FORMAT_VALUES)
        ),
        fallback_chain=tuple(str(x) for x in (pol_cls.get("fallback_chain") or FALLBACK_CHAIN)),
        local_path_policy=str(pol_cls.get("local_path_policy") or "strip_and_reference_attachment"),
        overflow_primary=str(overflow.get("primary") or "pinned_cloud_doc"),
        overflow_fallback_order=tuple(
            str(x) for x in (overflow.get("fallback_order") or ("pdf_attachment", "markdown_attachment"))
        ),
        external_channel_suppresses_surface=str(
            gating.get("external_channel_suppresses_surface") or "webui_workbench"
        ),
        origin_env=str(gating.get("origin_env") or "FRAGO_SESSION_ORIGIN"),
        channel_env=str(gating.get("channel_env") or "FRAGO_CHANNEL"),
        surface_env=str(gating.get("surface_env") or "FRAGO_SURFACE"),
        reply_style_env=str(gating.get("reply_style_env") or "FRAGO_REPLY_STYLE"),
        reply_style_enum=tuple(str(x) for x in (pol_cls.get("reply_style_enum") or ("card", "chat"))),
        chat_bubble_min_chunks=int(style_pol.get("chat_bubble_min_chunks", 2)),
        chat_bubble_max_chunks=int(style_pol.get("chat_bubble_max_chunks", 4)),
        chat_bubble_target_max_chars=int(style_pol.get("chat_bubble_target_max_chars", 240)),
        chat_bubble_delay_min_seconds=float(style_pol.get("chat_bubble_delay_min_seconds", 0.3)),
        chat_bubble_delay_max_seconds=float(style_pol.get("chat_bubble_delay_max_seconds", 0.6)),
        chat_bubble_default_delay_seconds=float(style_pol.get("chat_bubble_default_delay_seconds", 0.4)),
        collapse_secondary_sections_by_length=bool(
            collapse.get("collapse_secondary_sections_by_length", False)
        ),
        auto_collapse_allowed_triggers=tuple(
            str(x)
            for x in (
                collapse.get("allowed_triggers") or DEFAULT_AUTO_COLLAPSE_TRIGGERS
            )
        ),
        collapsible_detail_heading_keywords=tuple(
            str(x)
            for x in (
                collapse.get("detail_heading_keywords")
                or DEFAULT_COLLAPSIBLE_DETAIL_HEADING_KEYWORDS
            )
        ),
        collapsible_exclude_mermaid=bool(collapse.get("exclude_mermaid_sections", True)),
        trailing_interaction_guard_enabled=bool(trailing.get("enabled", True)),
        trailing_close_on_horizontal_rule=bool(
            trailing.get("close_on_horizontal_rule", True)
        ),
        trailing_strip_interactive_paragraphs=bool(
            trailing.get("strip_trailing_interactive_paragraphs", True)
        ),
        trailing_drop_empty_panel=bool(
            trailing.get("drop_empty_panel_after_strip", True)
        ),
        trailing_interactive_cue_phrases=tuple(
            str(x)
            for x in (
                trailing.get("interactive_cue_phrases")
                or DEFAULT_TRAILING_INTERACTIVE_CUE_PHRASES
            )
        ),
        multi_item_doc_enabled=bool(multi_doc.get("enabled", True)),
        multi_item_doc_min_items=int(multi_doc.get("min_items_threshold", 3)),
        multi_item_doc_min_decisions=int(multi_doc.get("min_decisions_threshold", 2)),
        multi_item_doc_group_default_permission=str(
            multi_doc.get("group_default_permission") or "edit"
        ),
        multi_item_doc_group_irreversible_requires_strong_auth=bool(
            multi_doc.get("group_irreversible_requires_strong_auth", True)
        ),
        multi_item_doc_group_doc_checkbox_grants_human_receipt=bool(
            multi_doc.get("group_doc_checkbox_grants_human_receipt", False)
        ),
        multi_item_doc_degrade_levels=tuple(
            str(x)
            for x in (
                multi_doc.get("degrade_levels")
                or (
                    "L1_full_interactive",
                    "L2_readonly_chat_reply",
                    "L3_attachment_fallback",
                )
            )
        ),
        group_context_enabled_channels=tuple(
            normalize_channel_family(str(x))
            for x in (group_ctx.get("enabled_channels") or ("feishu",))
        ),
        group_inject_sender_identity=bool(
            group_ctx.get("inject_sender_identity", True)
        ),
        group_inject_roster=bool(group_ctx.get("inject_group_roster", True)),
        group_roster_placement=str(
            group_ctx.get("roster_placement") or "batch_top_dedup_by_chat"
        ),
        group_roster_max_entries=max(
            1, int(group_ctx.get("group_roster_max_entries", 50))
        ),
        group_roster_cache_ttl_seconds=max(
            1.0, float(group_ctx.get("group_roster_cache_ttl_seconds", 600.0))
        ),
        group_roster_miss_ttl_seconds=max(
            1.0, float(group_ctx.get("group_roster_miss_ttl_seconds", 300.0))
        ),
        group_roster_max_pages=max(
            1, int(group_ctx.get("group_roster_max_pages", 5))
        ),
        group_require_at_sender=bool(
            group_ctx.get("require_at_sender_in_group", True)
        ),
        p2p_require_at_sender=bool(
            group_ctx.get("p2p_require_at_sender", False)
        ),
        group_degrade_without_permission=str(
            group_ctx.get("degrade_without_permission") or "id_only"
        ),
        group_ignore_app_sender_inbound=bool(
            group_ctx.get("ignore_app_sender_inbound", True)
        ),
    )


def get_channel_policy(channel: str | None) -> ChannelPolicyBundle:
    """Resolve ontology-backed rendering capability and delivery policy for a channel."""
    cap_cls, pol_cls = _load_ontology_channel_specs()
    family = normalize_channel_family(channel)
    profiles: dict[str, Any] = cap_cls.get("channel_profiles") or {}
    raw_profile = profiles.get(family) or profiles.get("default") or {}
    capability = _parse_capability(family, raw_profile)
    format_policy = _parse_format_policy(pol_cls)
    return ChannelPolicyBundle(
        channel_family=family,
        capability=capability,
        format_policy=format_policy,
    )


def resolve_pinned_doc_binding(
    channel: str | None,
    chat_id: str | None = None,
    *,
    config_path: Path | None = None,
) -> dict[str, Any] | None:
    """Look up optional pinned group cloud-doc binding from ``~/.frago/config.json``.

    Zero-config safe: returns ``None`` if config file does not exist or no
    pinned doc metadata is declared for the given channel / chat.
    """
    cfg_file = config_path if config_path is not None else DEFAULT_CONFIG_FILE
    if not cfg_file.is_file():
        return None
    try:
        raw = json.loads(cfg_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None

    channels = ((raw.get("task_ingestion") or {}).get("channels") or [])
    if not isinstance(channels, list):
        return None

    target_ch = (channel or "").strip()
    target_family = normalize_channel_family(channel)
    target_chat = (chat_id or "").strip()

    matched_channel: dict[str, Any] | None = None
    for ch in channels:
        if not isinstance(ch, dict):
            continue
        ch_name = str(ch.get("name") or "").strip()
        if target_ch and ch_name == target_ch:
            matched_channel = ch
            break
        if matched_channel is None and normalize_channel_family(ch_name) == target_family:
            matched_channel = ch

    if matched_channel is None:
        return None

    def _extract_doc_meta(source: dict[str, Any]) -> dict[str, Any] | None:
        token = str(source.get("pinned_doc_token") or "").strip()
        url = str(source.get("pinned_doc_url") or "").strip()
        overflow_target = str(source.get("overflow_target") or "").strip().lower()
        title = str(source.get("pinned_doc_title") or "").strip()
        if not (token or url or overflow_target == "pinned_doc"):
            return None
        from frago.channel_outbound_guard import resolve_channel_secret_profile

        eff_prof, _ = resolve_channel_secret_profile(
            str(matched_channel.get("name") or ""),
            matched_channel,
            explicit_secret_profile=str(source.get("secret_profile") or "").strip() or None,
        )
        return {
            "pinned_doc_token": token,
            "pinned_doc_url": url,
            "pinned_doc_title": title,
            "overflow_target": overflow_target or ("pinned_doc" if (token or url) else "attachment"),
            "secret_profile": eff_prof,
        }

    bindings = matched_channel.get("bindings") or []
    if target_chat and isinstance(bindings, list):
        for binding in bindings:
            if not isinstance(binding, dict):
                continue
            b_chat = str(binding.get("chat_id") or binding.get("match_chat_id") or "").strip()
            if b_chat and b_chat == target_chat:
                meta = _extract_doc_meta(binding)
                if meta is not None:
                    return meta

    return _extract_doc_meta(matched_channel)


def _format_detail_keyword_preview(policy: ChannelDeliveryFormatPolicySpec) -> str:
    """Build a concise human-readable preview of collapsible detail headings from ontology truth."""
    kws = policy.collapsible_detail_heading_keywords
    picked = [kw for kw in ("细节", "附录", "原始日志", "参考文件") if kw in kws]
    if not picked:
        picked = list(kws[:4])
    return "/".join(picked) if picked else "细节/附录/日志/参考文件"


def resolve_channel_reply_style(
    channel: str | None,
    *,
    employee_id: str | None = None,
    explicit_style: str | None = None,
    config_path: Path | None = None,
) -> str:
    """Resolve effective channel reply style (``'card'`` | ``'chat'``) from config & audience presets.

    Zero-config safe: returns ``'card'`` if config does not exist and no external_client
    audience is detected.
    """
    from frago.channel_outbound_guard import (
        find_channel_dict,
        load_channels_from_config,
        resolve_employee_audience,
    )
    from frago.ontology.runtime import (
        normalize_reply_style,
        resolve_effective_reply_style,
    )

    if explicit_style is not None:
        norm = normalize_reply_style(explicit_style)
        if norm is not None:
            return norm

    cfg_file = config_path if config_path is not None else DEFAULT_CONFIG_FILE
    channels = load_channels_from_config(config_path=cfg_file)
    ch_dict = find_channel_dict(channels, channel)
    ch_style = ch_dict.get("reply_style") if isinstance(ch_dict, dict) else None
    ch_tier = ch_dict.get("tenant_trust_tier") if isinstance(ch_dict, dict) else None
    eff_emp = str(
        employee_id
        or (ch_dict.get("default_employee_id") if isinstance(ch_dict, dict) else "")
        or ""
    ).strip() or None
    emp_audience = resolve_employee_audience(eff_emp)
    return resolve_effective_reply_style(
        ch_style,
        tenant_trust_tier=ch_tier,
        employee_audience=emp_audience,
    )


def build_channel_system_prompt(
    channel: str | None = None,
    *,
    reply_style: str | None = None,
) -> str:
    """Dynamically render system-level channel delivery constraints from ontology truth."""
    bundle = get_channel_policy(channel)
    cap = bundle.capability
    pol = bundle.format_policy

    if bundle.channel_family == "feishu":
        eff_style = (reply_style or "").strip().lower()
        if eff_style not in ("card", "chat"):
            eff_style = resolve_channel_reply_style(channel) if channel else "card"
        if eff_style == "chat":
            lines = [
                "[渠道投递约束]",
                "本会话的消息来源是飞书，当前通道已启用「对话气泡模式（chat）」。",
                (
                    f"自然分段对话契约：请照常一次性自然输出完整回复（口语清晰、自然分段落，每段精炼），"
                    f"回合结束时系统出站管线会确定性按自然段落自动拆为 {pol.chat_bubble_min_chunks}–{pol.chat_bubble_max_chunks} 条短气泡依次发出，"
                    "无需手动多次调用 `frago reply` 拆段；遇到紧凑表格、Mermaid 流程图、长代码块或交互决策卡会自动保结构完整呈现，"
                    f">{cap.comfortable_read_chars} 字超长报告正文只写 ≤{cap.overflow_summary_max_chars} 字摘要并自动走固定群云文档或 PDF 附件交付。"
                ),
                (
                    "长任务中途播报：仅在耗时较久、需要中途先告知进展时，调用免拆参的 `frago reply \"<一句进展>\"`"
                    "（自动继承当前机器人与会话，无需拼 channel / secret_profile / chat_id）。"
                ),
                (
                    "严禁输出本机 file:// 链接、/Users/... 私有绝对路径、GFM [^N] 脚注或调用 WebUI 专属组件"
                    "（如 frago app image）；产出文档、图表或图片请使用 frago agent attach 随本轮挂附件交付（随末条气泡按序发送）。"
                ),
                (
                    "如需人类拍板选择，可按飞书交互决策卡标准流程发起（决策卡自动压轴发在最后），"
                    "或在未启用决策卡时用清晰编号文字请对方回复序号。"
                ),
            ]
            return "\n".join(lines) + "\n"

        detail_preview = _format_detail_keyword_preview(pol)
        lines = [
            "[渠道投递约束]",
            "本会话的消息来源是飞书，当前通道采用「结构化卡片模式（card）」，你的最终回复文本会经系统出站排版管线发回来源飞书会话。",
            (
                f"排版与阅读契约：≤{cap.short_text_max_chars} 字且 ≤{cap.short_text_max_lines} 行的简短确认"
                "自动保持轻量纯文本；结构化汇报自动编排为飞书 Card 2.0 精致阅读卡"
                f"（仅支持 {cap.min_native_table_cols}–{cap.max_native_table_cols} 列且 ≤{cap.max_native_table_rows} 行紧凑表，"
                f"≥{cap.max_native_table_cols + 1} 列宽表请改写为「小标题 + 缩进要点」分层列表；"
                f">{cap.comfortable_read_chars} 字长文正文只给 ≤{cap.overflow_summary_max_chars} 字精炼摘要，"
                "完整内容写入本群固定云文档或经受控附件交付）。"
            ),
            (
                f"折叠边界：所有正常业务小节与收尾确认问话默认全展开，系统仅自动折叠「{detail_preview}」类辅料标题区块"
                f"与 >{cap.collapsible_code_min_lines} 行非 Mermaid 代码块；如需附技术细节可单列辅料标题，"
                "收尾确认问话与待拍板选项自然放在展开区或分隔线（---）之后。"
            ),
            (
                "严禁输出本机 file:// 链接、/Users/... 私有绝对路径、GFM [^N] 脚注或调用 WebUI 专属组件"
                "（如 frago app image）；产出文档、图表或图片请使用 frago agent attach 随本轮挂附件交付；"
                "长任务中途需先报进展时可用免拆参 `frago reply \"<一句进展>\"`。"
            ),
            (
                "如需人类拍板选择，可按飞书交互决策卡标准流程发起（或在未启用决策卡时用清晰编号文字请对方回复序号），"
                "严禁照搬 WebUI 专用指令。"
            ),
            (
                f"多事务信息同步与批量决策：当同批次存在 ≥{cap.multi_item_doc_min_items} 项并发待同步事务或 "
                f"≥{cap.multi_item_doc_min_decisions} 项独立待拍板决策（或 >{cap.comfortable_read_chars} 字且需人类勾选/高亮批注并持续回写进展）时，"
                "优先使用 `frago channel doc`（随包官方配方 `feishu_decision_doc`，自动继承当前机器人账号与对话上下文）创建三栏自动流转决策云文档，"
                "聊天只发一屏极简入口；1v1 私聊自动向本人授编辑勾选权，群聊默认全群可编辑勾选且不可逆高危动作强制回落聊天文字确认或 `--assignee` 决策卡。"
                "完整手册见 `frago book feishu-multisync-decision-doc`。"
            ),
        ]
        return "\n".join(lines) + "\n"

    lines = [
        "[渠道投递约束]",
        "本会话的消息来源是外部消息渠道，你的最终回复文本会经系统发回对应渠道。",
        (
            "严禁在外部消息渠道输出本机 file:// 链接、私有绝对路径、GFM [^N] 脚注或调用 WebUI 专属组件"
            "（如 frago app image / 前端交互卡）；产出文件或图片时请使用 frago agent attach 挂上附件随本轮交付。"
        ),
    ]
    return "\n".join(lines) + "\n"


def build_channel_reply_guide(
    channel: str | None = "feishu",
    *,
    pinned_doc_url: str | None = None,
    pinned_doc_title: str | None = None,
    active_decision_doc_url: str | None = None,
    active_decision_doc_title: str | None = None,
    reply_style: str | None = None,
) -> str:
    """Dynamically render per-batch channel reply guide from ontology truth."""
    bundle = get_channel_policy(channel)
    cap = bundle.capability
    pol = bundle.format_policy

    if bundle.channel_family != "feishu":
        return (
            "[外部渠道回复须知]\n"
            "- 回复方式：直接输出清晰结构化回复，系统会自动发回来源会话；严禁输出本机 file:// 链接或调用 WebUI 专属组件。\n"
            "- 发文件与图片：产出文档、表格或图片一律用 frago agent attach <绝对路径> 随本轮交付。"
        )

    eff_style = (reply_style or "").strip().lower()
    if eff_style not in ("card", "chat"):
        eff_style = resolve_channel_reply_style(channel) if channel else "card"

    if eff_style == "chat":
        lines = [
            "[飞书回复须知 · 对话气泡模式]",
            (
                f"- 自然分段输出：照常一次性写出清晰、分自然段的口语化完整回复，系统会自动拆分为"
                f" {pol.chat_bubble_min_chunks}–{pol.chat_bubble_max_chunks} 条短气泡依次发出（无需手动拆段调用 frago reply）。"
            ),
            (
                "- 结构与多模态完整保留：紧凑表格、Mermaid 流程图、长代码块会自动整块保留不被撕碎；"
                "文件与图片随末条气泡按序发出，交互决策卡自动压轴发在最后。"
            ),
            (
                f"- 严禁不可用语法：严禁输出 [名](file:///...)、本机 /Users/... 绝对路径、GFM [^N] 脚注、"
                f"≥{cap.max_native_table_cols + 1} 列宽 Markdown 表格（改用简洁分层要点）及 WebUI 专属 frago app image。"
            ),
            (
                "- 何时查上下文：遇到仅 @ 你、指代前文（「刚才那个 / 上面的 / 整理一下」）或缺少前情时，"
                "先用下方本群命令只拉最近部分消息（不必全量）。"
            ),
            (
                "- 长任务中途播报与附件：产出文档、表格或图片一律用 frago agent attach <绝对路径> 随本轮交付；"
                "仅当任务耗时较久需中途先告知进展时，调用免拆参 `frago reply \"<一句进展>\"`（自动继承来源会话与机器人账号，严禁绕道直调底层发信配方串号）。"
            ),
            (
                f"- 长文与固定群文档：超过 {cap.comfortable_read_chars} 字的深度汇报，正文只写 ≤{cap.overflow_summary_max_chars} 字精炼摘要，"
                "完整全文写入本群固定云文档（feishu_group_doc）或挂 PDF 附件；需人类拍板时按飞书决策卡标准流程或清晰编号选项请对方回复。"
            ),
        ]
        if pinned_doc_url:
            label = pinned_doc_title or "本群固定云文档"
            lines.append(f"- [本群固定承载文档] {label}: {pinned_doc_url}")
        if active_decision_doc_url:
            d_label = active_decision_doc_title or "当前活跃决策云文档"
            lines.append(f"- [当前活跃决策云文档] {d_label}: {active_decision_doc_url}")
        return "\n".join(lines)

    detail_preview = _format_detail_keyword_preview(pol)
    lines = [
        "[飞书回复须知]",
        (
            f"- 智能排版：≤{cap.short_text_max_chars} 字两行以内的简短回复保持纯文本；结构化汇报由系统自动编排为"
            "飞书 Card 2.0 阅读卡（先给结论再列要点，每段精炼）。"
        ),
        (
            f"- 折叠边界：正常业务小节与收尾问话默认全展开，仅「{detail_preview}」类辅料标题区块与 >{cap.collapsible_code_min_lines} 行非 Mermaid 代码自动折叠；"
            "如需附技术细节可单列辅料标题，收尾确认问话自然放展开区或分隔线（---）外。"
        ),
        (
            f"- 严禁不可用语法：严禁输出 [名](file:///...)、本机 /Users/... 绝对路径、GFM [^N] 脚注、"
            f"≥{cap.max_native_table_cols + 1} 列宽 Markdown 表格（改用「小标题 + 缩进要点」分层列表）"
            "及 WebUI 专属 frago app image。"
        ),
        (
            "- 何时查上下文：遇到仅 @ 你、指代前文（「刚才那个 / 上面的 / 整理一下」）或缺少前情时，"
            "先用下方本群命令只拉最近部分消息（不必全量）。"
        ),
        (
            "- 发文件与图片、长任务中途播报：产出文档、表格或图片一律用 frago agent attach <绝对路径> 随本轮交付"
            "（图片可随卡片图文混排或发飞书原生图，长文优先写入本群固定云文档，缺权时优先转 PDF 附件交付）；"
            "长任务耗时较久需中途先报进展时，直接调用免拆参 `frago reply \"<一句进展>\"`（自动继承当前机器人与会话，严禁绕道手拼底层发信配方）。"
        ),
        (
            f"- 长文与固定群文档：超过 {cap.comfortable_read_chars} 字的深度汇报，正文只写 ≤{cap.overflow_summary_max_chars} 字精炼摘要，"
            "完整全文写入本群固定云文档（feishu_group_doc）或挂 PDF 附件；需人类拍板时按飞书决策卡标准流程或清晰编号选项请对方回复。"
        ),
        (
            f"- 多事务决策云文档：同批次 ≥{cap.multi_item_doc_min_items} 项并发事务或 ≥{cap.multi_item_doc_min_decisions} 项独立待拍板决策时，"
            "改用 `frago channel doc`（`feishu_decision_doc`）创建三栏可勾选云文档并在聊天仅发一屏入口"
            "（群聊不可逆高危项须回落聊天确认或 `--assignee` 决策卡；细则见 `frago book feishu-multisync-decision-doc`）。"
        ),
    ]
    if pinned_doc_url:
        label = pinned_doc_title or "本群固定云文档"
        lines.append(f"- [本群固定承载文档] {label}: {pinned_doc_url}")
    if active_decision_doc_url:
        d_label = active_decision_doc_title or "当前活跃决策云文档"
        lines.append(f"- [当前活跃决策云文档] {d_label}: {active_decision_doc_url}")
    return "\n".join(lines)


def resolve_active_decision_doc_binding(
    channel: str | None,
    chat_id: str | None = None,
    *,
    frago_home: Path | None = None,
) -> dict[str, Any] | None:
    """Zero-config read-only lookup of the latest active decision cloud doc for ``chat_id``."""
    target_chat = str(chat_id or "").strip()
    if not target_chat or normalize_channel_family(channel) != "feishu":
        return None
    root = frago_home if frago_home is not None else FRAGO_HOME
    candidates: list[Path] = []
    # Standard recipe-data locations (owner user tree or legacy root)
    users_dir = root / "users"
    if users_dir.is_dir():
        for user_dir in sorted(users_dir.iterdir()):
            cand = user_dir / "recipe-data" / "feishu_decision_doc" / "ledger.json"
            if cand.is_file():
                candidates.append(cand)
    direct = root / "recipe-data" / "feishu_decision_doc" / "ledger.json"
    if direct.is_file():
        candidates.append(direct)

    target_channel = str(channel or "").strip()
    best: dict[str, Any] | None = None
    best_ts = ""
    for ledger_path in candidates:
        try:
            data = json.loads(ledger_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        docs = data.get("docs") if isinstance(data, dict) else None
        if not isinstance(docs, dict):
            continue
        for rec in docs.values():
            if not isinstance(rec, dict):
                continue
            if str(rec.get("chat_id") or "").strip() != target_chat:
                continue
            rec_ch = str(rec.get("channel_name") or "").strip()
            if target_channel and rec_ch and rec_ch != target_channel:
                continue
            if str(rec.get("status") or "active").strip().lower() != "active":
                continue
            url = str(rec.get("doc_url") or "").strip()
            if not url:
                continue
            updated = str(rec.get("updated_at") or rec.get("created_at") or "")
            if best is None or updated >= best_ts:
                best = {
                    "doc_token": str(rec.get("doc_token") or "").strip(),
                    "doc_url": url,
                    "title": str(rec.get("title") or "").strip(),
                    "updated_at": updated,
                }
                best_ts = updated
    return best


def diagnose_userdir_hook_rules(
    hook_rules_path: Path | None = None,
) -> dict[str, Any]:
    """Strictly READ-ONLY inspection of ``~/.frago/hook-rules.json`` (C4 guardrail).

    Detects ``source=userdir`` override copies of ``builtin-session-start-long-task-reporting``
    (or other userdir rules that inject CLI wide-table/file:// guidance without
    excluding ``FRAGO_SESSION_ORIGIN == 'channel'``) and produces an exact unified
    diff patch for human confirmation. NEVER writes to disk.
    """
    target_path = hook_rules_path if hook_rules_path is not None else DEFAULT_USER_HOOK_RULES_FILE
    result: dict[str, Any] = {
        "path": str(target_path),
        "exists": target_path.is_file(),
        "modified": False,
        "findings": [],
        "proposed_diff": "",
    }
    if not target_path.is_file():
        return result

    original_text = target_path.read_text(encoding="utf-8")
    try:
        data = json.loads(original_text)
    except json.JSONDecodeError as exc:
        result["error"] = f"Invalid JSON in {target_path}: {exc}"
        return result

    rules = data.get("rules")
    if not isinstance(rules, list):
        return result

    channel_gate = {
        "type": "env_ne",
        "name": "FRAGO_SESSION_ORIGIN",
        "value": "channel",
    }

    def _has_channel_gate(match_obj: Any) -> bool:
        if not isinstance(match_obj, dict):
            return False
        if (
            match_obj.get("type") == "env_ne"
            and match_obj.get("name") == "FRAGO_SESSION_ORIGIN"
            and match_obj.get("value") == "channel"
        ):
            return True
        if match_obj.get("type") == "all_of":
            return any(_has_channel_gate(c) for c in (match_obj.get("clauses") or []))
        return False

    patched_data = copy.deepcopy(data)
    patched_rules = patched_data.get("rules") or []
    any_patch = False

    for idx, rule in enumerate(rules):
        if not isinstance(rule, dict):
            continue
        rid = str(rule.get("id") or "")
        source = str(rule.get("source") or "")
        if rid != "builtin-session-start-long-task-reporting":
            continue
        if source and source != "userdir":
            continue

        match_obj = rule.get("match")
        disabled = bool(rule.get("disabled", False))
        has_gate = _has_channel_gate(match_obj)
        if not has_gate:
            result["findings"].append(
                {
                    "rule_id": rid,
                    "source": source or "userdir",
                    "disabled": disabled,
                    "current_match": match_obj,
                    "issue": (
                        "userdir 覆盖副本缺少 FRAGO_SESSION_ORIGIN != 'channel' 隔离闸门"
                        + ("（当前虽为 disabled=true，但仍按 ID 遮蔽随包规则，重新启用将向飞书注入 CLI 四列宽表指令）" if disabled else "（会向飞书渠道注入 CLI 四列宽表指令）")
                    ),
                    "recommended_action": (
                        "经主人确认后，为该条 match 追加 env_ne(FRAGO_SESSION_ORIGIN, 'channel')"
                        "（或直接移除此条重复的 userdir 副本以回落随包 builtin 规则）"
                    ),
                }
            )
            if isinstance(match_obj, dict) and match_obj.get("type") == "always":
                patched_rules[idx]["match"] = copy.deepcopy(channel_gate)
            elif isinstance(match_obj, dict) and match_obj.get("type") == "all_of":
                patched_rules[idx]["match"]["clauses"].append(copy.deepcopy(channel_gate))
            elif isinstance(match_obj, dict):
                patched_rules[idx]["match"] = {
                    "type": "all_of",
                    "clauses": [copy.deepcopy(match_obj), copy.deepcopy(channel_gate)],
                }
            else:
                patched_rules[idx]["match"] = copy.deepcopy(channel_gate)
            any_patch = True

    if any_patch:
        # Preserve formatting style (2-space indent, ensure_ascii=False)
        before_norm = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
        after_norm = json.dumps(patched_data, ensure_ascii=False, indent=2) + "\n"
        diff_lines = list(
            difflib.unified_diff(
                before_norm.splitlines(keepends=True),
                after_norm.splitlines(keepends=True),
                fromfile=f"a/{target_path.name}",
                tofile=f"b/{target_path.name}",
                n=3,
            )
        )
        result["proposed_diff"] = "".join(diff_lines)

    return result
