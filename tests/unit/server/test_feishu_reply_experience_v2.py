"""Comprehensive tests for PM-RELEASE-20261220-FEISHU-REPLY-EXPERIENCE (Phase B: B1–B3, C1–C6)."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import stat
import subprocess
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from frago.init.hook_binary import get_bundled_binary_path
from frago.ontology import (
    DomainClassRegistry,
    OntologyIntrospector,
)
from frago.ontology.runtime import (
    DeliverySurfaceState,
    derive_delivery_surface_state,
)
from frago.recipes.exceptions import RecipeValidationError
from frago.server.services.channel_policy import (
    ACTUAL_RENDER_FORMAT_VALUES,
    FALLBACK_CHAIN,
    RENDER_MODE_VALUES,
    diagnose_userdir_hook_rules,
    get_channel_policy,
    normalize_channel_family,
    resolve_pinned_doc_binding,
)
from frago.server.services.primary import delivery as pa_delivery
from frago.server.services.primary import rendering as pa_rendering
from frago.server.services.primary.outbound_formatter import (
    OutboundSanitizer,
    OverflowRouter,
    format_outbound_reply,
)
from frago.server.services.primary_agent_service import PrimaryAgentService
from frago.server.services.routing.channel_route_resolver import ChannelRouteResolver
from frago.server.services.task_lifecycle import TaskLifecycle

REPO_ROOT = Path(__file__).resolve().parents[3]
BUILTIN_RULES_PATH = REPO_ROOT / "src" / "frago" / "resources" / "hook" / "builtin-rules.json"


# =============================================================================
# B1: Ontology & Channel Policy Single Source of Truth (C1 + C2)
# =============================================================================


class TestB1OntologyAndChannelPolicy:
    def test_c1_ontology_extends_delivery_surface_without_duplicate_class(self) -> None:
        introspector = OntologyIntrospector()
        assert introspector.validate_schema_integrity() == []

        # C1: no duplicate SessionInteractionSurface class
        assert introspector.get_domain_class("SessionInteractionSurface") is None

        surf = introspector.get_domain_class("DeliverySurfaceState")
        assert surf is not None
        assert "external_channel" in surf["allowed_values"]
        assert DeliverySurfaceState.EXTERNAL_CHANNEL.value == "external_channel"

        assert derive_delivery_surface_state("channel", has_conv_key=True) == "external_channel"
        assert derive_delivery_surface_state("feishu", has_conv_key=True) == "external_channel"
        assert (
            derive_delivery_surface_state("terminal", surface_override="channel")
            == "external_channel"
        )
        assert derive_delivery_surface_state("web", has_conv_key=True) == "webui_workbench"

        # New classes compile cleanly in DomainClassRegistry
        reg = DomainClassRegistry()
        cap_cls = reg.get_class("ChannelRenderingCapability")
        pol_cls = reg.get_class("ChannelDeliveryFormatPolicy")
        assert cap_cls is not None
        assert pol_cls is not None

        cap_spec = reg.get_spec("ChannelRenderingCapability")
        assert cap_spec["rigidity"] == "~R"
        assert cap_spec["bearer_type"] == "CommunicationChannel"

        pol_spec = reg.get_spec("ChannelDeliveryFormatPolicy")
        assert pol_spec["rigidity"] == "+R"

        # reply_to_inbound_channel contract enriched
        contracts = {
            c["action_id"]: c for c in introspector.schema["kinetic_action_contracts"]
        }
        reply_c = contracts["reply_to_inbound_channel"]
        assert any("ChannelDeliveryFormatPolicy" in p for p in reply_c["contract"]["preconditions"])
        assert any("actual_render_format" in p for p in reply_c["contract"]["postconditions"])
        assert any("supports_file_uri" in inv for inv in reply_c["contract"]["invariants"])

    def test_c2_channel_policy_loads_frozen_thresholds_and_enums_from_ontology(self) -> None:
        bundle = get_channel_policy("feishu")
        cap = bundle.capability
        pol = bundle.format_policy

        assert normalize_channel_family("feishu:cli_aa86cd97a4b81ccb") == "feishu"
        assert get_channel_policy("feishu:cli_aa86cd97a4b81ccb") == bundle

        # C2 frozen thresholds
        assert cap.short_text_max_chars == 120
        assert cap.short_text_max_lines == 2
        assert cap.min_native_table_cols == 2
        assert cap.max_native_table_cols == 3
        assert cap.max_native_table_rows == 12
        assert cap.max_tables_per_card == 5
        assert cap.auto_collapse_secondary_sections is False
        assert cap.collapsible_min_chars == 0
        assert cap.collapsible_code_min_lines == 20
        assert cap.collapsible_title_max_chars == 12
        assert cap.comfortable_read_chars == 1800
        assert cap.overflow_summary_max_chars == 600
        assert cap.card_overflow_bytes == 26000
        assert cap.max_card_bytes == 28000
        assert cap.default_card_theme == "wathet"
        assert cap.supports_file_uri is False
        assert cap.supports_gfm_footnotes is False
        assert cap.supports_webui_app_cards is False
        assert cap.supports_wide_markdown_table is False

        # C2/C3 frozen enums and policies (incl. PM-RELEASE-20261227-FEISHU-COLLAPSE-FIX)
        assert pol.render_mode_enum == RENDER_MODE_VALUES == ("auto", "card", "post", "text")
        assert pol.actual_render_format_enum == ACTUAL_RENDER_FORMAT_VALUES == (
            "card_v2",
            "rich_post",
            "plain_text",
            "decision_card",
            "file",
            "image",
        )
        assert pol.fallback_chain == FALLBACK_CHAIN == ("card_v2", "rich_post", "plain_text")
        assert pol.overflow_primary == "pinned_cloud_doc"
        assert pol.overflow_fallback_order == ("pdf_attachment", "markdown_attachment")
        assert pol.collapse_secondary_sections_by_length is False
        assert pol.collapsible_detail_heading_keywords == (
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
        assert pol.collapsible_exclude_mermaid is True
        assert pol.trailing_interaction_guard_enabled is True
        assert pol.trailing_close_on_horizontal_rule is True
        assert pol.trailing_strip_interactive_paragraphs is True
        assert pol.trailing_drop_empty_panel is True

    def test_resolve_pinned_doc_binding_zero_config_and_configured(self, tmp_path: Path) -> None:
        missing = tmp_path / "nonexistent-config.json"
        assert resolve_pinned_doc_binding("feishu", "oc_1", config_path=missing) is None

        cfg = tmp_path / "config.json"
        cfg.write_text(
            json.dumps(
                {
                    "task_ingestion": {
                        "channels": [
                            {
                                "name": "feishu",
                                "secret_profile": "cli_bot1",
                                "bindings": [
                                    {
                                        "match_chat_id": "oc_group_1",
                                        "pinned_doc_token": "doxcnABC",
                                        "pinned_doc_url": "https://feishu.cn/docx/doxcnABC",
                                        "pinned_doc_title": "大助理档案",
                                    }
                                ],
                            }
                        ]
                    }
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        found = resolve_pinned_doc_binding("feishu", "oc_group_1", config_path=cfg)
        assert found is not None
        assert found["pinned_doc_token"] == "doxcnABC"
        assert found["pinned_doc_url"] == "https://feishu.cn/docx/doxcnABC"
        assert found["secret_profile"] == "cli_bot1"
        assert resolve_pinned_doc_binding("feishu", "oc_other", config_path=cfg) is None


# =============================================================================
# B2: Env Vars, Hook Rules Isolation, Prompt Alignment & C4 Read-Only Diagnostic
# =============================================================================


def _run_hook_engine(
    tmp_path: Path,
    *,
    event: str,
    env_overrides: dict[str, str | None],
    tool_name: str | None = None,
    tool_input: dict[str, Any] | None = None,
    prompt: str = "请帮我汇总今天进展",
) -> dict[str, Any]:
    home_dir = tmp_path / f"home_{uuid.uuid4().hex[:8]}"
    hook_dir = home_dir / ".frago" / "hook"
    hook_dir.mkdir(parents=True, exist_ok=True)
    (hook_dir / "builtin-rules.json").write_text(
        BUILTIN_RULES_PATH.read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    temp_dir = tmp_path / f"tmp_{uuid.uuid4().hex[:8]}"
    temp_dir.mkdir(parents=True, exist_ok=True)

    payload_obj: dict[str, Any] = {
        "session_id": f"sess-{uuid.uuid4().hex[:10]}",
        "hook_event_name": event,
    }
    if event == "UserPromptSubmit":
        payload_obj["prompt"] = prompt
    if tool_name:
        payload_obj["tool_name"] = tool_name
        payload_obj["tool_input"] = tool_input or {}

    env = os.environ.copy()
    env["HOME"] = str(home_dir)
    env["TMPDIR"] = str(temp_dir)
    env["TEMP"] = str(temp_dir)
    env["TMP"] = str(temp_dir)
    from tests.conftest import clean_frago_env_dict

    clean_frago_env_dict(env)
    env.pop("FRAGO_PA", None)
    for k, v in env_overrides.items():
        if v is None:
            env.pop(k, None)
        else:
            env[k] = v

    binary = get_bundled_binary_path()
    proc = subprocess.run(
        [str(binary), "--engine"],
        input=json.dumps(payload_obj, ensure_ascii=False),
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        check=True,
    )
    return json.loads(proc.stdout)


class TestB2EnvHooksAndPrompts:
    def test_channel_route_resolver_injects_frago_channel_and_surface(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from frago.init.models import Config, TaskIngestionChannel, TaskIngestionConfig
        from frago.server.services.routing import channel_route_resolver as mod

        fake_cfg = Config(
            main_agent_kernel="coreagent",
            task_ingestion=TaskIngestionConfig(
                channels=[
                    TaskIngestionChannel(
                        name="feishu",
                        poll_recipe="feishu_stream_messages",
                        notify_recipe="feishu_send_message",
                        default_agent_kernel="coreagent",
                    ),
                    TaskIngestionChannel(
                        name="feishu:cli_multi",
                        poll_recipe="feishu_stream_messages",
                        notify_recipe="feishu_send_message",
                        default_agent_kernel="coreagent",
                    ),
                ]
            ),
        )
        monkeypatch.setattr(mod.config_manager, "load_config", lambda: fake_cfg)
        monkeypatch.setattr(mod, "core_installed", lambda _k: True)
        resolver = ChannelRouteResolver()

        r_feishu = resolver.resolve("feishu", "feishu:group:oc_1", {"chat_id": "oc_1"})
        assert r_feishu.env["FRAGO_SESSION_ORIGIN"] == "channel"
        assert r_feishu.env["FRAGO_CHANNEL"] == "feishu"
        assert r_feishu.env["FRAGO_SURFACE"] == "channel"
        assert r_feishu.env["FRAGO_CONV_KEY"] == "feishu:group:oc_1"

        r_multi = resolver.resolve("feishu:cli_multi", "feishu:group:oc_2", {"chat_id": "oc_2"})
        assert r_multi.env["FRAGO_SESSION_ORIGIN"] == "channel"
        assert r_multi.env["FRAGO_CHANNEL"] == "feishu"
        assert r_multi.env["FRAGO_SURFACE"] == "channel"

        # WebUI PA tab operating on a Feishu conv_key retains Feishu channel identity
        r_cli_on_feishu = resolver.resolve("cli", "feishu:group:oc_1", {})
        assert r_cli_on_feishu.env["FRAGO_SESSION_ORIGIN"] == "channel"
        assert r_cli_on_feishu.env["FRAGO_CHANNEL"] == "feishu"
        assert r_cli_on_feishu.env["FRAGO_SURFACE"] == "channel"

        # Pure CLI / WebUI conv_key stays webui surface with no FRAGO_CHANNEL
        r_cli = resolver.resolve("cli", "cli-local-1", {})
        assert r_cli.env["FRAGO_SESSION_ORIGIN"] == "web"
        assert r_cli.env["FRAGO_SURFACE"] == "webui"
        assert "FRAGO_CHANNEL" not in r_cli.env

    @pytest.mark.real_agent
    def test_frago_core_audit_rules_passes(self, tmp_path: Path) -> None:
        """Validate all bundled builtin-rules.json rules via frago-core --match-only.

        Note: ``frago-core --audit-rules`` reads compile-time ``env!("CARGO_MANIFEST_DIR")/src/review.rs``
        and therefore panics in isolated containers / CI without the Rust source tree, nor does it
        validate ``$HOME/.frago/hook/builtin-rules.json``. ``--match-only`` loads and compiles all
        bundled rules from ``$HOME/.frago/hook/builtin-rules.json`` cleanly in any environment.
        """
        raw_rules = BUILTIN_RULES_PATH.read_text(encoding="utf-8")
        rules_doc = json.loads(raw_rules)
        rule_ids = {r["id"] for r in rules_doc["rules"]}
        assert len(rule_ids) >= 56

        home_dir = tmp_path / "audit_home"
        hook_dir = home_dir / ".frago" / "hook"
        hook_dir.mkdir(parents=True)
        (hook_dir / "builtin-rules.json").write_text(raw_rules, encoding="utf-8")

        events = [
            {"session_id": "audit-s1", "hook_event_name": "SessionStart"},
            {
                "session_id": "audit-s1",
                "hook_event_name": "UserPromptSubmit",
                "prompt": "请帮我汇总今天进展",
            },
            {
                "session_id": "audit-s1",
                "hook_event_name": "PreToolUse",
                "tool_name": "Read",
                "tool_input": {"file_path": "/tmp/a.md"},
            },
            {
                "session_id": "audit-s1",
                "hook_event_name": "PostToolUse",
                "tool_name": "Read",
                "tool_input": {"file_path": "/tmp/a.md"},
            },
        ]
        jsonl = "\n".join(json.dumps(e, ensure_ascii=False) for e in events) + "\n"
        binary = get_bundled_binary_path()
        base_env = {"HOME": str(home_dir), "PATH": os.environ.get("PATH", "/usr/bin:/bin")}

        scenarios = {
            "feishu": {
                **base_env,
                "FRAGO_CONV_KEY": "feishu:group:oc_audit",
                "FRAGO_SESSION_ORIGIN": "channel",
                "FRAGO_CHANNEL": "feishu",
                "FRAGO_SURFACE": "channel",
            },
            "webui": {
                **base_env,
                "FRAGO_CONV_KEY": "conv-webui-audit",
                "FRAGO_SESSION_ORIGIN": "web",
                "FRAGO_SURFACE": "webui",
            },
        }
        matched: dict[str, list[list[str]]] = {}
        for name, env in scenarios.items():
            res = subprocess.run(
                [str(binary), "--match-only"],
                input=jsonl,
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
            )
            assert res.returncode == 0, f"{name} failed: {res.stderr}"
            assert res.stderr.strip() == "", f"{name} unexpected rule warning: {res.stderr}"
            lines = [ln for ln in res.stdout.splitlines() if ln.strip()]
            assert len(lines) == len(events), f"{name} line count mismatch: {res.stdout!r}"
            parsed_rows: list[list[str]] = []
            for ln in lines:
                arr = json.loads(ln)
                assert isinstance(arr, list)
                assert all(isinstance(rid, str) and rid in rule_ids for rid in arr)
                parsed_rows.append(arr)
            matched[name] = parsed_rows

        fs_start, fs_prompt, _fs_pre, fs_post = matched["feishu"]
        assert "builtin-session-start-channel-feishu-guide" in fs_start
        assert "builtin-session-start-delivery-mandate" in fs_start
        assert "builtin-session-start-delivery-image-webui" not in fs_start
        assert "builtin-session-start-long-task-reporting" not in fs_start
        assert "builtin-prompt-channel-feishu-contract" in fs_prompt
        assert "builtin-prompt-decision-card-channel" in fs_prompt
        assert "builtin-prompt-file-links" not in fs_prompt
        assert "builtin-prompt-image-grid" not in fs_prompt
        assert "builtin-prompt-decision-card" not in fs_prompt
        assert "builtin-post-tool-cite-sources" not in fs_post

        wb_start, wb_prompt, _wb_pre, wb_post = matched["webui"]
        assert "builtin-session-start-delivery-mandate" in wb_start
        assert "builtin-session-start-delivery-image-webui" in wb_start
        assert "builtin-session-start-long-task-reporting" in wb_start
        assert "builtin-session-start-channel-feishu-guide" not in wb_start
        assert "builtin-prompt-file-links" in wb_prompt
        assert "builtin-prompt-image-grid" in wb_prompt
        assert "builtin-prompt-decision-card" in wb_prompt
        assert "builtin-prompt-channel-feishu-contract" not in wb_prompt
        assert "builtin-prompt-decision-card-channel" not in wb_prompt
        assert "builtin-post-tool-cite-sources" in wb_post

    @pytest.mark.real_agent
    def test_hook_isolation_feishu_vs_webui_via_real_frago_core_engine(
        self, tmp_path: Path
    ) -> None:
        feishu_env = {
            "FRAGO_CONV_KEY": "feishu:group:oc_1",
            "FRAGO_SESSION_ORIGIN": "channel",
            "FRAGO_CHANNEL": "feishu",
            "FRAGO_SURFACE": "channel",
        }
        webui_env = {
            "FRAGO_CONV_KEY": "conv-webui-1",
            "FRAGO_SESSION_ORIGIN": "web",
            "FRAGO_SURFACE": "webui",
        }

        # 1) SessionStart: Feishu gets delivery attach + Feishu guide; ZERO WebUI image / CLI wide table
        fs_start = _run_hook_engine(tmp_path, event="SessionStart", env_overrides=feishu_env)
        fs_start_ctx = fs_start.get("hookSpecificOutput", {}).get("additionalContext", "")
        assert "frago agent attach" in fs_start_ctx
        assert "【飞书渠道阅读与交付契约 MUST】" in fs_start_ctx
        assert "【输出格式·CLI 场景 MUST】" not in fs_start_ctx
        assert "【图片展示·WebUI 场景 MUST】" not in fs_start_ctx

        wb_start = _run_hook_engine(tmp_path, event="SessionStart", env_overrides=webui_env)
        wb_start_ctx = wb_start.get("hookSpecificOutput", {}).get("additionalContext", "")
        assert "frago agent attach" in wb_start_ctx
        assert "frago app image" in wb_start_ctx
        assert "【输出格式·CLI 场景 MUST】" in wb_start_ctx
        assert "【飞书渠道阅读与交付契约 MUST】" not in wb_start_ctx

        # 2) UserPromptSubmit: Feishu gets Feishu contract + channel decision branch; ZERO WebUI rules
        fs_prompt = _run_hook_engine(tmp_path, event="UserPromptSubmit", env_overrides=feishu_env)
        fs_prompt_ctx = fs_prompt.get("hookSpecificOutput", {}).get("additionalContext", "")
        assert "【飞书阅读契约】" in fs_prompt_ctx
        assert "【外部渠道拍板指引】" in fs_prompt_ctx
        assert "【引用或交付本地文件/目录用 file:// 链接】" not in fs_prompt_ctx
        assert "【展示图片就出网格卡】" not in fs_prompt_ctx
        assert "【要人拍板就出卡片】" not in fs_prompt_ctx

        wb_prompt = _run_hook_engine(tmp_path, event="UserPromptSubmit", env_overrides=webui_env)
        wb_prompt_ctx = wb_prompt.get("hookSpecificOutput", {}).get("additionalContext", "")
        assert "【引用或交付本地文件/目录用 file:// 链接】" in wb_prompt_ctx
        assert "【展示图片就出网格卡】" in wb_prompt_ctx
        assert "【要人拍板就出卡片】" in wb_prompt_ctx
        assert "【飞书阅读契约】" not in wb_prompt_ctx

        # 3) PostToolUse (non-agy) & PreToolUse (agy): Feishu gets ZERO GFM [^N] citation rules
        fs_post = _run_hook_engine(
            tmp_path,
            event="PostToolUse",
            tool_name="Read",
            tool_input={"file_path": "/tmp/a.md"},
            env_overrides={**feishu_env, "FRAGO_HARNESS": "claude"},
        )
        assert "[^N]" not in fs_post.get("hookSpecificOutput", {}).get("additionalContext", "")

        fs_pre_agy = _run_hook_engine(
            tmp_path,
            event="PreToolUse",
            tool_name="Read",
            tool_input={"file_path": "/tmp/a.md"},
            env_overrides={**feishu_env, "FRAGO_HARNESS": "agy"},
        )
        assert "[^N]" not in fs_pre_agy.get("hookSpecificOutput", {}).get("additionalContext", "")

        # WebUI still gets GFM [^N] citation rules (zero regression)
        wb_post = _run_hook_engine(
            tmp_path,
            event="PostToolUse",
            tool_name="Read",
            tool_input={"file_path": "/tmp/a.md"},
            env_overrides={**webui_env, "FRAGO_HARNESS": "claude"},
        )
        assert "[^N]" in wb_post.get("hookSpecificOutput", {}).get("additionalContext", "")

        wb_pre_agy = _run_hook_engine(
            tmp_path,
            event="PreToolUse",
            tool_name="Read",
            tool_input={"file_path": "/tmp/a.md"},
            env_overrides={**webui_env, "FRAGO_HARNESS": "agy"},
        )
        assert "[^N]" in wb_pre_agy.get("hookSpecificOutput", {}).get("additionalContext", "")

    def test_c4_diagnose_userdir_hook_rules_is_strictly_read_only(self, tmp_path: Path) -> None:
        fake_user_rules = tmp_path / "hook-rules.json"
        sample = {
            "version": 1,
            "rules": [
                {
                    "id": "builtin-session-start-long-task-reporting",
                    "source": "userdir",
                    "event": "SessionStart",
                    "match": {"type": "always"},
                    "action": {"type": "inject_literal", "text": "CLI table"},
                    "disabled": True,
                }
            ],
        }
        raw = json.dumps(sample, ensure_ascii=False, indent=2) + "\n"
        fake_user_rules.write_text(raw, encoding="utf-8")
        before_hash = hashlib.sha256(fake_user_rules.read_bytes()).hexdigest()

        diag = diagnose_userdir_hook_rules(fake_user_rules)

        after_hash = hashlib.sha256(fake_user_rules.read_bytes()).hexdigest()
        assert before_hash == after_hash  # Byte-for-byte zero mutation
        assert diag["modified"] is False
        assert len(diag["findings"]) == 1
        assert diag["findings"][0]["rule_id"] == "builtin-session-start-long-task-reporting"
        assert "FRAGO_SESSION_ORIGIN" in diag["proposed_diff"]
        assert '"value": "channel"' in diag["proposed_diff"]

    def test_rendering_injects_dynamic_feishu_guide_and_optional_pinned_doc(self) -> None:
        svc = SimpleNamespace(_schedule_msg_map={})
        rendered = pa_rendering.format_queue_messages(
            svc,
            [
                {
                    "type": "user_message",
                    "channel": "feishu",
                    "msg_id": "om_1",
                    "prompt": "汇报一下进展",
                    "reply_context": {
                        "chat_id": "oc_group_a",
                        "chat_name": "大助理",
                        "pinned_doc_url": "https://feishu.cn/docx/doxcn123",
                        "pinned_doc_title": "大助理工作档案",
                    },
                }
            ],
        )
        assert "Card 2.0" in rendered
        assert "只能发送纯文本" not in rendered
        assert "无法渲染交互卡" not in rendered
        assert "[本群固定承载文档] 大助理工作档案: https://feishu.cn/docx/doxcn123" in rendered
        assert "frago recipe run feishu_stream_messages" in rendered


# =============================================================================
# B3: Outbound Sanitizer, Overflow Router & TaskLifecycle Negotiation (C2/C3/C5)
# =============================================================================


class TestB3OutboundFormatterAndCapabilityNegotiation:
    def test_sanitizer_strips_file_uri_private_paths_footnotes_and_wide_tables(self) -> None:
        cap = get_channel_policy("feishu").capability
        raw = (
            "结论已完成[^1]，详见 [设计方案](file:///Users/alice/.frago/data/frago-dev/plan.md#L10-L20) "
            "与 [报告](file:///Users/alice/reports/final.pdf)，另有裸路径 "
            "/Users/alice/.frago/data/frago-dev/notes.md。\n\n"
            "| 能力项 | 状态 |\n"
            "| --- | --- |\n"
            "| Card 2.0 | 已上线 |\n"
            "| 路径清洗 | 已上线 |\n\n"
            "| 时刻 | 谁 | 对什么 | 做了什么 |\n"
            "| --- | --- | --- | --- |\n"
            "| 09:00 | 开发 | 飞书管线 | 完成改造 |\n\n"
            '[^1]: [官方文档](https://open.feishu.cn/document "摘要")\n'
            "[^2]: [本地笔记](file:///Users/alice/.frago/data/frago-dev/local.md)\n"
        )
        san = OutboundSanitizer.sanitize(
            raw,
            cap,
            attachments=[{"kind": "file", "path": "/Users/alice/reports/final.pdf"}],
        )
        assert "file://" not in san.text
        assert "/Users/alice" not in san.text
        assert "[^1]" not in san.text
        assert "[^2]" not in san.text
        assert "`设计方案`" in san.text
        assert "`报告`（见随附文件）" in san.text
        # Compact 2-column table preserved for Card 2.0 native table
        assert "| 能力项 | 状态 |" in san.text
        # 4-column wide table converted to hierarchical list
        assert "| 时刻 | 谁 | 对什么 | 做了什么 |" not in san.text
        assert "- **09:00**" in san.text
        assert "  - 谁：开发" in san.text
        assert san.wide_tables_converted == 1
        # HTTPS footnote preserved cleanly as 参考来源
        assert "**参考来源**" in san.text
        assert "[官方文档](https://open.feishu.cn/document)" in san.text
        # Scrubbed references contain no /Users/<user>/.frago/ prefix
        assert all("/Users/" not in ref for ref in san.stripped_references)

    def test_overflow_router_tier0_tier1_headless_vs_headed_and_collapsible(self) -> None:
        # Tier 0: <= 120 chars, <= 2 non-empty lines, no Markdown
        p0 = OverflowRouter.route(channel="feishu", text="收到，正在帮你核查权限，稍后回报。")
        assert p0.reply_params["render_mode"] == "text"
        assert p0.requested_format == "plain_text"
        assert "card_title" not in p0.reply_params

        # Tier 1 headless: structured Markdown WITHOUT H1/card_title -> no header color bar
        p1_headless = OverflowRouter.route(
            channel="feishu",
            text="已完成核查：\n- 权限正常\n- 接口可用",
        )
        assert p1_headless.reply_params["render_mode"] == "card"
        assert "card_title" not in p1_headless.reply_params
        assert "card_theme" not in p1_headless.reply_params

        # Tier 1 headed: leading # H1 -> wathet header + H1 stripped from body
        p1_headed = OverflowRouter.route(
            channel="feishu",
            text="# 飞书体验升级进展\n\n第一阶段已完成，全部测试通过。",
        )
        assert p1_headed.reply_params["render_mode"] == "card"
        assert p1_headed.reply_params["card_title"] == "飞书体验升级进展"
        assert p1_headed.reply_params["card_theme"] == "wathet"
        assert not p1_headed.reply_params["text"].startswith("# 飞书体验升级进展")

        # Auto-collapsible: > 20-line code block + 细节 section
        big_code = "```python\n" + "\n".join(f"x_{i} = {i}" for i in range(25)) + "\n```"
        p1_collapse = OverflowRouter.route(
            channel="feishu",
            text=f"# 发布总结\n\n核心已完成。\n\n{big_code}\n\n## 技术细节与完整排查记录\n\n这里是详细日志。",
        )
        secs = p1_collapse.reply_params.get("collapsible_sections") or []
        assert len(secs) >= 2
        assert all(s["expanded"] is False for s in secs)
        assert all(len(s["title"]) <= 12 for s in secs)

    def test_overflow_tier2_pinned_doc_primary_and_c3_pdf_first_fallback(
        self, tmp_path: Path
    ) -> None:
        long_text = "# 深度架构调研报告\n\n结论：系统化演进可彻底消除飞书裸符号。\n\n" + (
            "- 要点条目：飞书 Card 2.0 支持原生表格、折叠区、图文混排与固定群文档。\n" * 60
        )
        assert len(long_text) > 1800

        # 1) Primary path: pinned group cloud doc succeeds
        p_doc = OverflowRouter.route(
            channel="feishu",
            text=long_text,
            reply_context={"chat_id": "oc_group_1"},
            pinned_doc_writer=lambda **_kw: {"doc_url": "https://feishu.cn/docx/doxcnOK"},
            staging_root=tmp_path / "staging",
        )
        assert p_doc.overflow_mode == "pinned_doc"
        assert p_doc.attachments == []
        assert p_doc.reply_params["render_mode"] == "card"
        assert p_doc.reply_params["action_links"][0]["url"] == "https://feishu.cn/docx/doxcnOK"
        assert p_doc.reply_params["action_links"][0]["type"] == "primary"

        # 2) C3 Fallback: pinned doc fails (99991672) -> PDF FIRST inside 0700 private staging dir
        def _fake_pdf_exporter(_md: str, out_pdf: Path) -> bool:
            out_pdf.write_bytes(b"%PDF-1.4\n%mock pdf\n")
            return True

        p_pdf = OverflowRouter.route(
            channel="feishu",
            text=long_text,
            reply_context={"chat_id": "oc_group_1"},
            pinned_doc_writer=lambda **_kw: (_ for _ in ()).throw(RuntimeError("99991672 Access denied")),
            pdf_exporter=_fake_pdf_exporter,
            staging_root=tmp_path / "staging",
        )
        try:
            assert p_pdf.overflow_mode == "attachment"
            assert p_pdf.overflow_attachment_format == "pdf"
            assert p_pdf.degraded is True
            assert len(p_pdf.attachments) == 1
            att_path = Path(p_pdf.attachments[0]["path"])
            assert att_path.suffix == ".pdf"
            assert att_path.is_file()
            assert len(p_pdf.staging_dirs) == 1
            sdir = p_pdf.staging_dirs[0]
            assert stat.S_IMODE(sdir.stat().st_mode) == 0o700
            assert str(tmp_path / "staging") in str(sdir)
        finally:
            p_pdf.cleanup_staging()
        assert not sdir.exists()

        # 3) C3 Secondary fallback: PDF exporter unavailable -> .md attachment
        p_md = OverflowRouter.route(
            channel="feishu",
            text=long_text,
            pdf_exporter=lambda _md, _out: False,
            staging_root=tmp_path / "staging",
        )
        try:
            assert p_md.overflow_mode == "attachment"
            assert p_md.overflow_attachment_format == "md"
            att_path = Path(p_md.attachments[0]["path"])
            assert att_path.suffix == ".md"
            assert att_path.is_file()
            sdir_md = p_md.staging_dirs[0]
        finally:
            p_md.cleanup_staging()
        assert not sdir_md.exists()

    def test_c5_sec_e01_fallback_session_never_writes_doc_or_attaches_overflow(
        self, tmp_path: Path
    ) -> None:
        long_text = "全局系统告警：" + ("详细信息记录。" * 400)
        doc_called = False

        def _should_not_run(**_kw: Any) -> dict[str, Any]:
            nonlocal doc_called
            doc_called = True
            return {"doc_url": "https://bad"}

        plan = format_outbound_reply(
            channel="feishu",
            text=long_text,
            attachments=[{"kind": "file", "path": "/tmp/should_drop.pdf"}],
            reply_context={"chat_id": "oc_group_1"},
            is_fallback_session=True,
            pinned_doc_writer=_should_not_run,
            staging_root=tmp_path / "staging",
        )
        assert doc_called is False
        assert plan.attachments == []
        assert plan.staging_dirs == []
        assert plan.overflow_mode == "none"

    def test_task_lifecycle_capability_negotiation_v4_inline_images_and_v3_fallback(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        img = tmp_path / "chart.png"
        img.write_bytes(b"\x89PNG\r\n\x1a\nfake")
        doc = tmp_path / "report.pdf"
        doc.write_bytes(b"%PDF-1.4\nfake")

        # --- Case 1: v4 recipe supports render_mode + inline_images -> image promoted with readable_files ---
        v4_calls: list[dict[str, Any]] = []

        class _V4Registry:
            def find(self, _name: str) -> Any:
                return SimpleNamespace(
                    metadata=SimpleNamespace(
                        inputs={
                            "text": {},
                            "reply_context": {},
                            "render_mode": {},
                            "card_title": {},
                            "card_theme": {},
                            "inline_images": {},
                            "action_links": {},
                            "collapsible_sections": {},
                            "reply_to_message_id": {},
                            "clean_local_paths": {},
                            "file_path": {},
                            "image_path": {},
                            "decision_card": {},
                        }
                    )
                )

        class _V4Runner:
            registry = _V4Registry()

            def run(self, recipe, params=None, secret_profile=None, readable_files=None):  # noqa: ARG002
                v4_calls.append(
                    {"params": dict(params or {}), "readable_files": list(readable_files or [])}
                )
                return {
                    "status": "ok",
                    "data": {
                        "message_id": f"om_{len(v4_calls)}",
                        "actual_render_format": "card_v2" if len(v4_calls) == 1 else "file",
                        "degraded": False,
                    },
                }

        import frago.recipes.runner as runner_mod

        monkeypatch.setattr(runner_mod, "RecipeRunner", _V4Runner)
        monkeypatch.setattr(
            TaskLifecycle,
            "_resolve_channel_delivery",
            staticmethod(lambda _ch: ("feishu_send_message", "cli_bot")),
        )

        res_v4 = TaskLifecycle().deliver(
            "feishu",
            {
                "text": "图文汇报正文",
                "render_mode": "card",
                "card_title": "日报",
                "card_theme": "wathet",
                "clean_local_paths": False,
            },
            reply_context={"chat_id": "oc_1"},
            attachments=[
                {"kind": "image", "path": str(img)},
                {"kind": "file", "path": str(doc)},
            ],
        )
        assert res_v4["status"] == "ok"
        assert res_v4["actual_render_format"] == "card_v2"
        assert res_v4["degraded"] is False
        # 2 calls total: 1 card (with inline_images=[img]) + 1 standalone file (doc)
        assert len(v4_calls) == 2
        assert v4_calls[0]["params"]["inline_images"] == [str(img.resolve())]
        assert img.resolve() in v4_calls[0]["readable_files"]
        assert v4_calls[0]["params"]["clean_local_paths"] is False
        assert v4_calls[1]["params"]["file_path"] == str(doc.resolve())
        assert len(res_v4["sent_attachments"]) == 2

        # --- Case 2: legacy v3 recipe does NOT declare render_mode -> gracefully degrades to plain text ---
        v3_calls: list[dict[str, Any]] = []

        class _V3Registry:
            def find(self, _name: str) -> Any:
                return SimpleNamespace(
                    metadata=SimpleNamespace(
                        inputs={
                            "text": {},
                            "reply_context": {},
                            "file_path": {},
                            "image_path": {},
                            "decision_card": {},
                        }
                    )
                )

        class _V3Runner:
            registry = _V3Registry()

            def run(self, recipe, params=None, secret_profile=None, readable_files=None):  # noqa: ARG002
                v3_calls.append(dict(params or {}))
                return {"status": "ok", "data": {"message_id": "om_v3"}}

        monkeypatch.setattr(runner_mod, "RecipeRunner", _V3Runner)
        res_v3 = TaskLifecycle().deliver(
            "feishu",
            {
                "text": "清洗后的正文",
                "render_mode": "card",
                "card_title": "日报",
                "card_theme": "wathet",
                "clean_local_paths": False,
            },
            reply_context={"chat_id": "oc_1"},
        )
        assert res_v3["status"] == "ok"
        assert res_v3["degraded"] is True
        assert res_v3["actual_render_format"] == "plain_text"
        assert "render_mode" not in v3_calls[0]
        assert "card_title" not in v3_calls[0]
        assert v3_calls[0]["text"] == "清洗后的正文"

        # --- Case 3: runtime RecipeValidationError on v4 formatting keys -> auto retry plain text ---
        retry_calls: list[dict[str, Any]] = []

        class _FlakyRunner:
            def run(self, recipe, params=None, secret_profile=None, readable_files=None):  # noqa: ARG002
                p = dict(params or {})
                retry_calls.append(p)
                if "render_mode" in p:
                    raise RecipeValidationError("feishu_send_message", ["unknown input: render_mode"])
                return {"status": "ok", "data": {"message_id": "om_retry"}}

        monkeypatch.setattr(runner_mod, "RecipeRunner", _FlakyRunner)
        res_retry = TaskLifecycle().deliver(
            "feishu",
            {"text": "正文", "render_mode": "card", "card_title": "标题"},
            reply_context={"chat_id": "oc_1"},
        )
        assert res_retry["status"] == "ok"
        assert res_retry["degraded"] is True
        assert len(retry_calls) == 2
        assert "render_mode" not in retry_calls[1]

    def test_delivery_cleans_overflow_staging_even_when_lifecycle_raises(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("FRAGO_OUTBOX_DIR", str(tmp_path / "outbox"))
        monkeypatch.setenv("FRAGO_OUTBOX_STAGING_DIR", str(tmp_path / "staging"))

        svc = PrimaryAgentService.__new__(PrimaryAgentService)
        svc._reply_context_cache = {}
        svc._conv_route_cache = {}
        svc._reply_failed_depth = {}
        svc._message_queue = asyncio.Queue()
        svc._schedule_msg_map = {}
        svc._lifecycle = MagicMock()
        svc._lifecycle.deliver.side_effect = RuntimeError("network boom")
        svc._broadcast_pa_event = AsyncMock()
        svc._warn_bareword_paths = MagicMock()

        long_text = "# 长文测试\n\n" + ("这是一段很长的汇报内容用于触发超长分流与暂存目录清理验证。\n" * 100)
        with pytest.raises(RuntimeError, match="network boom"):
            asyncio.run(
                pa_delivery.deliver(
                    svc,
                    long_text,
                    {
                        "channel": "feishu",
                        "conv_key": "feishu:group:oc_cleanup",
                        "reply_context": {"chat_id": "oc_cleanup"},
                    },
                )
            )
        staging_dir = tmp_path / "staging"
        assert not staging_dir.exists() or list(staging_dir.iterdir()) == []

    def test_mermaid_block_preserved_by_outbound_formatter_for_v4_1_rendering(
        self, tmp_path: Path
    ) -> None:
        # > 20-line Mermaid flowchart MUST NOT be collapsed as an ordinary code snippet,
        # while a > 20-line Python block in the same reply IS still collapsed.
        mermaid_lines = [
            "```mermaid",
            "flowchart LR",
            "    A[立项与任务派发]:::done --> B[选题调研与引文]:::doing",
            "    B --> C[论证与容器基准]:::todo",
            "    C --> D[实验与数据锁版]:::todo",
            "    D --> E[撰写与投递打包]:::todo",
            *[f"    %% padding step {i}" for i in range(1, 20)],
            "```",
        ]
        mermaid_block = "\n".join(mermaid_lines)
        py_block = "```python\n" + "\n".join(f"v_{i} = {i}" for i in range(25)) + "\n```"

        # Case 1: > 20-line Mermaid + > 20-line Python in Tier 1 reply
        reply_md = f"# 论文流水线进展\n\n核心进展正常。\n\n{mermaid_block}\n\n{py_block}"
        plan = OverflowRouter.route(channel="feishu", text=reply_md)
        assert plan.reply_params["render_mode"] == "card"
        assert "```mermaid" in plan.reply_params["text"]
        assert "flowchart LR" in plan.reply_params["text"]
        secs = plan.reply_params.get("collapsible_sections") or []
        assert len(secs) == 1
        assert "```python" in secs[0]["content"]
        assert all("```mermaid" not in s["content"] for s in secs)

        # Case 2: Non-detail H2 section containing Mermaid in a > 1000-char Tier 1 reply
        # stays at top-level body (not auto-collapsed by secondary-long heuristic).
        sec1_padding = "。".join(f"要点说明条目{i}内容完整核验通过" for i in range(42))
        long_tier1 = (
            "# 阶段总结\n\n"
            f"## 阶段一进展\n\n{sec1_padding}\n\n"
            f"## 流程进度图\n\n{mermaid_block}\n\n"
            "## 技术细节\n\n这里是内部日志详情。"
        )
        assert 1000 < len(long_tier1) <= 1800
        plan_h2 = OverflowRouter.route(channel="feishu", text=long_tier1)
        assert "```mermaid" in plan_h2.reply_params["text"]
        secs_h2 = plan_h2.reply_params.get("collapsible_sections") or []
        assert any("技术细节" in s["title"] for s in secs_h2)
        assert all("流程进度图" not in s["title"] for s in secs_h2)

        # Case 3: Tier 2 overflow summary NEVER leaks raw Mermaid lines into summary bullets
        overflow_md = (
            "# 长文总报告\n\n"
            f"{mermaid_block}\n\n"
            "结论：全链路回归通过。\n\n"
            + ("- 扩展说明：这是超长正文内容，用于触发溢出分流保护。\n" * 65)
        )
        assert len(overflow_md) > 1800
        plan_ov = OverflowRouter.route(
            channel="feishu",
            text=overflow_md,
            pdf_exporter=lambda _md, _out: False,
            staging_root=tmp_path / "staging_mermaid",
        )
        try:
            assert plan_ov.overflow_mode == "attachment"
            summary_text = plan_ov.reply_params["text"]
            assert "flowchart LR" not in summary_text
            assert ":::done" not in summary_text
            assert "```mermaid" not in summary_text
        finally:
            plan_ov.cleanup_staging()

    def test_bundled_feishu_send_message_v4_1_mermaid_dual_layer_compat(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import importlib.util
        import sys

        import frago
        from frago.recipes.runtime import frago_recipe as frago_recipe_mod

        bundled_dir = (
            Path(frago.__file__).resolve().parent
            / "resources"
            / "recipes"
            / "atomic"
            / "system"
            / "feishu_send_message"
        )
        recipe_md = (bundled_dir / "recipe.md").read_text(encoding="utf-8")
        assert "version: 4.2.0" in recipe_md
        had_pycache = (bundled_dir / "__pycache__").exists()

        # Copy into tmp_path before importing so Python never creates __pycache__ inside bundled resources
        tmp_recipe = tmp_path / "feishu_send_message_v4_1.py"
        tmp_recipe.write_text((bundled_dir / "recipe.py").read_text(encoding="utf-8"), encoding="utf-8")
        monkeypatch.setitem(sys.modules, "frago_recipe", frago_recipe_mod)
        # Suppress bare Recipe.main() auto-dispatch during module import in unit tests
        monkeypatch.setattr(
            frago_recipe_mod.Recipe, "main", classmethod(lambda cls, argv=None: None)
        )

        spec = importlib.util.spec_from_file_location(
            "bundled_feishu_send_message_v4_1",
            tmp_recipe,
        )
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        # Feed outbound_formatter output directly into bundled v4.1.0 Mermaid handler
        raw_reply = (
            "# 学术流水线进度\n\n"
            "当前处于选题调研阶段：\n\n"
            "```mermaid\n"
            "flowchart LR\n"
            "    A[立项与任务派发]:::done --> B[选题调研与引文]:::doing\n"
            "    B --> C[论证与容器基准]:::todo\n"
            "```"
        )
        plan = OverflowRouter.route(channel="feishu", text=raw_reply)
        formatted_body = plan.reply_params["text"]
        assert mod.has_mermaid_block(formatted_body)

        inst = mod.FeishuSendMessage.__new__(mod.FeishuSendMessage)
        inst.warn = lambda _msg: None

        # Tier 1: Mock PNG render + upload -> inline img slot with img_key
        valid_png = b"\x89PNG\r\n\x1a\n" + (b"\x00" * 320)

        def _fake_render_ok(_code: str, out_png: Path, timeout: int = 10) -> tuple[bool, str]:  # noqa: ARG001
            out_png.write_bytes(valid_png)
            return True, "mock_ok"

        monkeypatch.setattr(mod, "render_mermaid_to_png", _fake_render_ok)
        inst._upload_image = lambda _client, _png: "img_v3_mermaid_mock"
        stats_t1 = {"rendered": 0, "fallback": 0}
        rep_t1, slot_map_t1 = inst._prepare_mermaid_for_card(
            None, formatted_body, counter=[0], stats=stats_t1
        )
        assert stats_t1 == {"rendered": 1, "fallback": 0}
        assert len(slot_map_t1) == 1
        img_el = next(iter(slot_map_t1.values()))
        assert img_el["tag"] == "img"
        assert img_el["img_key"] == "img_v3_mermaid_mock"
        assert "flowchart LR" not in rep_t1

        # Tier 2: Mock render failure -> visual progress chain fallback, ZERO raw syntax leak
        monkeypatch.setattr(
            mod,
            "render_mermaid_to_png",
            lambda _code, _png, timeout=10: (False, "no_browser_in_container"),
        )
        stats_t2 = {"rendered": 0, "fallback": 0}
        rep_t2, slot_map_t2 = inst._prepare_mermaid_for_card(
            None, formatted_body, counter=[0], stats=stats_t2
        )
        assert stats_t2 == {"rendered": 0, "fallback": 1}
        assert slot_map_t2 == {}
        assert "✅ 立项与任务派发" in rep_t2
        assert "🔄 选题调研与引文" in rep_t2
        assert "⬜ 论证与容器基准" in rep_t2
        assert "flowchart LR" not in rep_t2
        assert ":::done" not in rep_t2
        assert (bundled_dir / "__pycache__").exists() == had_pycache


# =============================================================================
# PM-RELEASE-20261227-FEISHU-COLLAPSE-FIX: Dual-Path Anti-Regression Matrix
# =============================================================================

_INCIDENT_1052_FDE_SAMPLE = """确实漏了这条演进主轴：V2 后半程（原 P06–P09）直接拆成「工具、安全、组织、两周验证」四个切片，缺少「从哪起步、先部署什么、怎样一层层走向新生产关系与新组织关系」的阶梯骨架。

建议 **保留 P01–P05 不动**，在后半程通过 **「新增 1 页总纲 + 原 4 页按阶梯升维」** 补齐（全册 10 页，每页仍守 3–4 个极简「点」和留白）：

### 建议补充与落位（P06–P10）
- **新增 P06（插在原 P05「两堵墙」之后）· 转型起点与三阶演进全景**
  - 先立全局阶梯，再进分项拆墙：**起点**（选 1 个高频刚需点 + 最小种子队 + 轻量私有中控，不动老摊子）→ **第一阶 · 新生产关系**（做法与素材沉入公司底座，人定标准、数字员工扛执行）→ **第二阶 · 新组织关系**（从人盯人开长会，演化为骨干掌舵、技术管接口、数字岗位跨部门接力）→ **第三阶 · 能力外溢**（稳态后接通官方接口与能力复制）。
- **调整原 P06 → 顺延 P07 · 第一阶落地：起点部署什么，如何建立「新生产关系」**
  - 开头补 1 个「起点部署形态」点（私有中控底座 + 飞书单入口 + 挂载既有工具），再用图文、视频、监控三条产线实证：生产资料与做事规程如何从个人电脑转为公司持续复利。
- **保留原 P07 → 顺延 P08 · 新生产关系的边界兜底**
  - 沿用「本地留存、外协隔离、算力明账封顶、合规写死」，明确定位为新生产关系的资产安全与成本兜底。
- **升级原 P08 → 顺延 P09 · 第二阶落地：如何切向「新组织关系」**
  - 在「先扛脏活 + 种子队角色升级」基础上，点透组织关系的实质转化：告别靠开会人盯人对齐，转向「一人带一队数字员工」的人机混编协同（骨干做审片与策略掌舵，内部技术做系统与接口主角）。
- **收口原 P09 → 顺延 P10 · 落回「第 0 步起点动作」**
  - 明确标出两周验证即整个演进阶梯的「第 0 步」：零硬件重投入、1 个体验群跑 3–5 组真样本，凭硬指标验真后再按阶梯逐层铺开。

### 调整后的跨页承接
`P05 两堵墙 → 新增 P06 起点与三阶全景 → P07–P08 起点部署与新生产关系 → P09 新组织关系切换 → P10 第 0 步启动验真`

您看这套落位是否符合预期？需要我按这个结构调整并出 V3 审阅稿吗（或有哪几页想调整顺序与合并，直接告诉我）？"""


def _load_bundled_feishu_send_module(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import importlib.util
    import sys

    import frago
    from frago.recipes.runtime import frago_recipe as frago_recipe_mod

    bundled_dir = (
        Path(frago.__file__).resolve().parent
        / "resources"
        / "recipes"
        / "atomic"
        / "system"
        / "feishu_send_message"
    )
    tmp_recipe = tmp_path / f"feishu_send_message_collapse_{uuid.uuid4().hex[:8]}.py"
    tmp_recipe.write_text((bundled_dir / "recipe.py").read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setitem(sys.modules, "frago_recipe", frago_recipe_mod)
    monkeypatch.setattr(
        frago_recipe_mod.Recipe, "main", classmethod(lambda cls, argv=None: None)
    )
    spec = importlib.util.spec_from_file_location(tmp_recipe.stem, tmp_recipe)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _card_expanded_markdown_text(card: dict[str, Any]) -> str:
    elements = (card.get("body") or {}).get("elements") or []
    return "\n\n".join(
        str(el.get("content") or "") for el in elements if el.get("tag") == "markdown"
    )


def _card_collapsible_panels(card: dict[str, Any]) -> list[dict[str, Any]]:
    elements = (card.get("body") or {}).get("elements") or []
    return [el for el in elements if el.get("tag") == "collapsible_panel"]


def _panel_text(panel: dict[str, Any]) -> str:
    sub = panel.get("elements") or []
    return "\n".join(str(el.get("content") or "") for el in sub if el.get("tag") == "markdown")


class TestC2CollapseRevision20261227:
    """Comprehensive dual-path anti-regression suite for PM-RELEASE-20261227-FEISHU-COLLAPSE-FIX."""

    def test_four_sources_ontology_alignment_and_prompt_consistency(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from frago.server.services.channel_policy import (
            build_channel_reply_guide,
            build_channel_system_prompt,
        )
        from frago.server.services.primary import outbound_formatter as of_mod

        bundle = get_channel_policy("feishu")
        mod = _load_bundled_feishu_send_module(tmp_path, monkeypatch)

        # 1. Unified 13-item detail heading whitelist matches across ontology, outbound_formatter & bundled recipe
        assert bundle.format_policy.collapsible_detail_heading_keywords == mod._DETAIL_SECTION_KEYWORDS
        assert of_mod._COLLAPSIBLE_HEADING_KEYWORDS == bundle.format_policy.collapsible_detail_heading_keywords
        assert bundle.format_policy.trailing_interactive_cue_phrases == mod._TRAILING_INTERACTIVE_CUE_PHRASES
        assert bundle.capability.auto_collapse_secondary_sections is False
        assert bundle.capability.collapsible_min_chars == 0
        assert mod.COLLAPSE_LONG_TEXT_THRESHOLD == 0

        # 2. Ontology-driven prompts expose concise collapse boundary without legacy >1000 blind-fold wording
        sys_prompt = build_channel_system_prompt("feishu")
        reply_guide = build_channel_reply_guide("feishu")
        for text in (sys_prompt, reply_guide):
            assert "默认全展开" in text
            assert "细节/附录/原始日志/参考文件" in text
            assert ">20 行非 Mermaid 代码" in text
            assert "分隔线（---）" in text
            assert "1,000" not in text
            assert "1000" not in text

        # 3. builtin-rules.json Feishu entries have zero stale >1000 collapse wording
        rules_doc = json.loads(BUILTIN_RULES_PATH.read_text(encoding="utf-8"))
        feishu_rules = [
            r for r in rules_doc["rules"] if "feishu" in str(r.get("id") or "").lower()
        ]
        assert len(feishu_rules) >= 2
        for rule in feishu_rules:
            txt = str((rule.get("action") or {}).get("text") or "")
            assert "1,000" not in txt
            assert "1000" not in txt

    def test_incident_1052_fde_sample_never_collapses_on_both_paths_and_e2e(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        assert len(_INCIDENT_1052_FDE_SAMPLE) == 1052
        mod = _load_bundled_feishu_send_module(tmp_path, monkeypatch)

        # Path A: OverflowRouter.route (server outbound compilation pipeline)
        plan = OverflowRouter.route(channel="feishu", text=_INCIDENT_1052_FDE_SAMPLE)
        assert plan.reply_params["render_mode"] == "card"
        assert plan.overflow_mode == "none"
        assert not (plan.reply_params.get("collapsible_sections") or [])
        body_a = plan.reply_params["text"]
        assert "建议补充与落位（P06–P10）" in body_a
        assert "调整后的跨页承接" in body_a
        assert "您看这套落位是否符合预期？需要我按这个结构调整并出 V3 审阅稿吗（或有哪几页想调整顺序与合并，直接告诉我）？" in body_a

        # Path B: Direct call to bundled feishu_send_message.build_reading_card_2_0
        card_b = mod.build_reading_card_2_0(_INCIDENT_1052_FDE_SAMPLE)
        assert _card_collapsible_panels(card_b) == []
        expanded_b = _card_expanded_markdown_text(card_b)
        assert "建议补充与落位（P06–P10）" in expanded_b
        assert "调整后的跨页承接" in expanded_b
        assert "您看这套落位是否符合预期？需要我按这个结构调整并出 V3 审阅稿吗（或有哪几页想调整顺序与合并，直接告诉我）？" in expanded_b

        # End-to-end Path A -> Path B
        card_e2e = mod.build_reading_card_2_0(
            plan.reply_params["text"],
            card_title=plan.reply_params.get("card_title", ""),
            collapsible_sections=plan.reply_params.get("collapsible_sections") or [],
        )
        assert _card_collapsible_panels(card_e2e) == []
        expanded_e2e = _card_expanded_markdown_text(card_e2e)
        assert "建议补充与落位（P06–P10）" in expanded_e2e
        assert "调整后的跨页承接" in expanded_e2e
        assert "您看这套落位是否符合预期？" in expanded_e2e

    def test_long_multi_section_business_card_1200_to_1750_chars_never_folds_both_paths(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        mod = _load_bundled_feishu_send_module(tmp_path, monkeypatch)
        long_business = (
            "# 季度交付推进方案\n\n"
            "## 一、客户痛点与目标对齐\n"
            + ("本阶段围绕核心交付链路打通真实业务闭环，明确各角色边界与验收标准，避免空转与重复沟通。" * 11)
            + "\n\n## 二、实施节奏与里程碑\n"
            + ("第一周完成基线盘点与样板间联调，第二周跑通全量主流程压测并沉淀标准交付手册。" * 11)
            + "\n\n### 三、资源投入与风险对策\n"
            + ("保持现有团队规模不变，通过标准化模板与自动化巡检降低返工成本，关键节点每日复盘。" * 11)
            + "\n\n### 四、下一步确认事项\n"
            "以上三段计划已按优先级排好，您看节奏安排是否需要微调？"
        )
        assert 1200 <= len(long_business) <= 1750

        # Path A
        plan = OverflowRouter.route(channel="feishu", text=long_business)
        assert plan.reply_params["render_mode"] == "card"
        assert not (plan.reply_params.get("collapsible_sections") or [])
        for heading in ("一、客户痛点与目标对齐", "二、实施节奏与里程碑", "三、资源投入与风险对策", "四、下一步确认事项"):
            assert heading in plan.reply_params["text"]
        assert "您看节奏安排是否需要微调？" in plan.reply_params["text"]

        # Path B
        card = mod.build_reading_card_2_0(long_business)
        assert _card_collapsible_panels(card) == []
        expanded = _card_expanded_markdown_text(card)
        for heading in ("一、客户痛点与目标对齐", "二、实施节奏与里程碑", "三、资源投入与风险对策", "四、下一步确认事项"):
            assert heading in expanded
        assert "您看节奏安排是否需要微调？" in expanded

    def test_whitelisted_detail_sections_long_code_refs_and_mermaid_exemption_both_paths(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        mod = _load_bundled_feishu_send_module(tmp_path, monkeypatch)

        # 1. All 13 whitelisted keywords (case-insensitive) fold on BOTH paths
        for kw_heading in (
            "## 技术细节",
            "### 附录",
            "### 原始日志",
            "### 参考文件",
            "### 排查过程",
            "### 排查细节",
            "### 完整日志",
            "### 详细日志",
            "### Details",
            "### APPENDIX",
            "### Raw Log",
            "### References",
        ):
            sample = f"核心结论正常。\n\n{kw_heading}\n这是需要收纳的辅料记录条目。"
            plan = OverflowRouter.route(channel="feishu", text=sample)
            secs_a = plan.reply_params.get("collapsible_sections") or []
            assert len(secs_a) == 1, f"Path A failed to fold {kw_heading}"
            assert secs_a[0]["expanded"] is False
            assert "这是需要收纳的辅料记录条目。" in secs_a[0]["content"]

            card_b = mod.build_reading_card_2_0(sample)
            panels_b = _card_collapsible_panels(card_b)
            assert len(panels_b) == 1, f"Path B failed to fold {kw_heading}"
            assert panels_b[0]["expanded"] is False
            assert "这是需要收纳的辅料记录条目。" in _panel_text(panels_b[0])

        # 2. >20-line non-Mermaid code + scrubbed local reference + explicit collapsible_sections
        long_code = "```python\n" + "\n".join(f"line_{i} = {i}" for i in range(24)) + "\n```"
        sample_mixed = (
            "核查结论：见 [日志](file:///Users/alice/.frago/data/frago-dev/run.log)。\n\n"
            f"{long_code}"
        )
        plan_m = OverflowRouter.route(
            channel="feishu",
            text=sample_mixed,
            collapsible_sections=[{"title": "手动折叠区", "content": "显式传入内容", "expanded": False}],
        )
        secs_m = plan_m.reply_params.get("collapsible_sections") or []
        titles_m = [s["title"] for s in secs_m]
        assert any("手动折叠区" in t for t in titles_m)
        assert any("代码片段" in t for t in titles_m)
        assert any("本机参考" in t for t in titles_m)

        cleaned_b, refs_b = mod.clean_local_file_paths(sample_mixed)
        card_m = mod.build_reading_card_2_0(
            cleaned_b,
            collapsible_sections=[{"title": "手动折叠区", "content": "显式传入内容", "expanded": False}],
            collected_refs=refs_b,
        )
        panels_m = _card_collapsible_panels(card_m)
        assert len(panels_m) == 3

        # 3. Detail heading containing Mermaid MUST NOT collapse on either path
        detail_with_mermaid = (
            "主流程核查完成。\n\n"
            "### 技术细节\n"
            "```mermaid\n"
            "flowchart LR\n"
            "    A[检查]:::done --> B[发布]:::doing\n"
            "```"
        )
        plan_mm = OverflowRouter.route(channel="feishu", text=detail_with_mermaid)
        assert not (plan_mm.reply_params.get("collapsible_sections") or [])
        assert "```mermaid" in plan_mm.reply_params["text"]

        card_mm = mod.build_reading_card_2_0(detail_with_mermaid)
        assert _card_collapsible_panels(card_mm) == []
        assert "✅ 检查" in _card_expanded_markdown_text(card_mm)

    def test_guardrail_horizontal_rule_natural_closure_and_code_fence_immunity_both_paths(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        mod = _load_bundled_feishu_send_module(tmp_path, monkeypatch)

        # 1. Standalone horizontal rule closes detail section; content after HR stays expanded
        for hr in ("---", "***", "___"):
            sample = (
                "核心结论：已完成回归。\n\n"
                "### 技术细节\n"
                "查询耗时 118ms，命中一级缓存。\n\n"
                f"{hr}\n\n"
                "以上结果已同步归档，下一步推进灰度发布。"
            )
            plan = OverflowRouter.route(channel="feishu", text=sample)
            secs = plan.reply_params.get("collapsible_sections") or []
            assert len(secs) == 1
            assert "查询耗时 118ms" in secs[0]["content"]
            assert "下一步推进灰度发布" not in secs[0]["content"]
            assert "以上结果已同步归档，下一步推进灰度发布。" in plan.reply_params["text"]

            card = mod.build_reading_card_2_0(sample)
            panels = _card_collapsible_panels(card)
            assert len(panels) == 1
            assert "查询耗时 118ms" in _panel_text(panels[0])
            assert "下一步推进灰度发布" not in _panel_text(panels[0])
            assert "以上结果已同步归档，下一步推进灰度发布。" in _card_expanded_markdown_text(card)

        # 2. Horizontal rule INSIDE a fenced code block does NOT prematurely split the detail panel;
        #    the trailing question after the code block is still rescued by trailing interaction stripping.
        sample_yaml_hr = (
            "配置检查完成。\n\n"
            "### 附录\n"
            "```yaml\n"
            "---\n"
            "mode: strict\n"
            "---\n"
            "```\n\n"
            "您看这个配置是否可以直接生效？"
        )
        plan_y = OverflowRouter.route(channel="feishu", text=sample_yaml_hr)
        secs_y = plan_y.reply_params.get("collapsible_sections") or []
        assert len(secs_y) == 1
        assert "mode: strict" in secs_y[0]["content"]
        assert "您看这个配置是否可以直接生效？" not in secs_y[0]["content"]
        assert "您看这个配置是否可以直接生效？" in plan_y.reply_params["text"]

        card_y = mod.build_reading_card_2_0(sample_yaml_hr)
        panels_y = _card_collapsible_panels(card_y)
        assert len(panels_y) == 1
        assert "mode: strict" in _panel_text(panels_y[0])
        assert "您看这个配置是否可以直接生效？" not in _panel_text(panels_y[0])
        assert "您看这个配置是否可以直接生效？" in _card_expanded_markdown_text(card_y)

    def test_guardrail_trailing_interaction_stripping_and_no_false_positive_both_paths(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        mod = _load_bundled_feishu_send_module(tmp_path, monkeypatch)

        cases = [
            (
                "question_mark",
                "已完成排查。\n\n### 附录\n堆栈显示上游超时 3 次。\n\n您看是否需要我现在重试？",
                "堆栈显示上游超时 3 次。",
                "您看是否需要我现在重试？",
            ),
            (
                "letter_options",
                "方案已备齐。\n\n### 附录\n基准延迟 42ms，内存占用正常。\n\nA. 立即切换生产流量\nB. 保留灰度观察 24 小时\nC. 暂停变更",
                "基准延迟 42ms",
                "A. 立即切换生产流量",
            ),
            (
                "bold_letter_options",
                "方案已备齐。\n\n### 附录\n基准延迟 42ms。\n\n- **A**：立即部署\n- **B**：明日再看",
                "基准延迟 42ms",
                "- **A**：立即部署",
            ),
            (
                "cta_without_question_mark",
                "日志已归档。\n\n### 技术细节\n共扫描 18 个分片，0 异常。\n\n请确认上述方案无误，如有调整直接告诉我。",
                "共扫描 18 个分片",
                "请确认上述方案无误，如有调整直接告诉我。",
            ),
            (
                "numbered_options_plus_reply_cta",
                "诊断完成。\n\n### 排查过程\n端口 8093 处于健康状态。\n\n1. 立即同步本机配方\n2. 仅保留仓库代码改动\n\n请回复 1 或 2。",
                "端口 8093 处于健康状态。",
                "1. 立即同步本机配方",
            ),
        ]

        for label, sample, expected_folded, expected_expanded in cases:
            # Path A
            plan = OverflowRouter.route(channel="feishu", text=sample)
            secs = plan.reply_params.get("collapsible_sections") or []
            assert len(secs) == 1, f"[{label}] Path A panel count mismatch"
            assert expected_folded in secs[0]["content"], f"[{label}] Path A missing folded body"
            assert expected_expanded not in secs[0]["content"], f"[{label}] Path A swallowed tail"
            assert expected_expanded in plan.reply_params["text"], f"[{label}] Path A missing expanded tail"

            # Path B
            card = mod.build_reading_card_2_0(sample)
            panels = _card_collapsible_panels(card)
            assert len(panels) == 1, f"[{label}] Path B panel count mismatch"
            assert expected_folded in _panel_text(panels[0]), f"[{label}] Path B missing folded body"
            assert expected_expanded not in _panel_text(panels[0]), f"[{label}] Path B swallowed tail"
            assert expected_expanded in _card_expanded_markdown_text(card), f"[{label}] Path B missing expanded tail"

        # Non-interactive technical numbered list inside detail section MUST stay folded (no false stripping)
        tech_only = (
            "改动摘要已完成。\n\n"
            "### 技术细节\n"
            "具体参数调整如下：\n\n"
            "1. `timeout_ms` 从 5000 调整为 8000\n"
            "2. `max_retries` 从 2 调整为 3"
        )
        plan_t = OverflowRouter.route(channel="feishu", text=tech_only)
        secs_t = plan_t.reply_params.get("collapsible_sections") or []
        assert len(secs_t) == 1
        assert "timeout_ms" in secs_t[0]["content"]
        assert "max_retries" in secs_t[0]["content"]
        assert "timeout_ms" not in plan_t.reply_params["text"]

        card_t = mod.build_reading_card_2_0(tech_only)
        panels_t = _card_collapsible_panels(card_t)
        assert len(panels_t) == 1
        assert "timeout_ms" in _panel_text(panels_t[0])
        assert "timeout_ms" not in _card_expanded_markdown_text(card_t)

    def test_guardrail_empty_panel_protection_after_strip_or_hr_both_paths(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        mod = _load_bundled_feishu_send_module(tmp_path, monkeypatch)

        # Case 1: Detail section contains ONLY a trailing question -> 0 collapsible panels
        only_question = "已完成核对。\n\n### 附录\n您看是否可以直接发版？"
        plan_q = OverflowRouter.route(channel="feishu", text=only_question)
        assert not (plan_q.reply_params.get("collapsible_sections") or [])
        assert "您看是否可以直接发版？" in plan_q.reply_params["text"]

        card_q = mod.build_reading_card_2_0(only_question)
        assert _card_collapsible_panels(card_q) == []
        assert "您看是否可以直接发版？" in _card_expanded_markdown_text(card_q)

        # Case 2: Detail section starts with horizontal rule (empty before HR) -> 0 collapsible panels
        empty_before_hr = "已完成核对。\n\n### 技术细节\n---\n全部指标正常，无需额外操作。"
        plan_hr = OverflowRouter.route(channel="feishu", text=empty_before_hr)
        assert not (plan_hr.reply_params.get("collapsible_sections") or [])
        assert "全部指标正常，无需额外操作。" in plan_hr.reply_params["text"]

        card_hr = mod.build_reading_card_2_0(empty_before_hr)
        assert _card_collapsible_panels(card_hr) == []
        assert "全部指标正常，无需额外操作。" in _card_expanded_markdown_text(card_hr)
