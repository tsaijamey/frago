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
        assert cap.collapsible_min_chars == 1000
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

        # C2/C3 frozen enums and policies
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
    for key in (
        "FRAGO_PA",
        "FRAGO_CONV_KEY",
        "FRAGO_AGENT_ROLE",
        "FRAGO_STOP_CHECK",
        "FRAGO_SURFACE",
        "FRAGO_SESSION_ORIGIN",
        "FRAGO_CHANNEL",
        "FRAGO_HARNESS",
        "FRAGO_UNATTENDED",
        "FRAGO_EMPLOYEE_ID",
    ):
        env.pop(key, None)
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

    def test_frago_core_audit_rules_passes(self, tmp_path: Path) -> None:
        home_dir = tmp_path / "audit_home"
        hook_dir = home_dir / ".frago" / "hook"
        hook_dir.mkdir(parents=True)
        (hook_dir / "builtin-rules.json").write_text(
            BUILTIN_RULES_PATH.read_text(encoding="utf-8"),
            encoding="utf-8",
        )
        binary = get_bundled_binary_path()
        res = subprocess.run(
            [str(binary), "--audit-rules"],
            env={"HOME": str(home_dir), "PATH": os.environ.get("PATH", "/usr/bin:/bin")},
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        assert res.returncode == 0, res.stderr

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
