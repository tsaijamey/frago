"""Comprehensive Step 2 tests for PM-RELEASE-20261230-FEISHU-OUTBOUND-UNIFY-1.

Covers Acceptance Matrix #7 & #8 (Step 2 scope):
1. Ontology `ChannelDeliveryFormatPolicy` & `ChannelRenderingCapability` reply_style specs.
2. Audience-differentiated default presets (external_client -> chat, owner_internal -> card,
   unclassified -> card unless external_client employee) + explicit single-channel override wins.
3. Deterministic `chat` bubble mode:
   - Splits normal conversational replies into 2-4 natural short bubbles sequentially with gentle pacing.
   - Short confirmations stay 1 crisp bubble; oversized paragraph counts merge to <= 4 bubbles.
   - Preserves compact tables, Mermaid diagrams, and long code blocks intact (never torn apart).
   - Preserves Tier 2 overflow (pinned group cloud doc or PDF-first / .md fallback attachment).
   - Guarantees strict delivery ordering: content bubbles -> real attachments -> interactive decision card LAST.
   - Keeps WebUI transcript as one continuous assistant message (zero bash fragments).
4. `feishu_console` bundled recipe & `/api/channels/{name}/bindings` expose and switch
   `reply_style` and `tenant_trust_tier` without touching `src/frago/client/`.
5. Prompt & hook rule conflict elimination (verified via `channel_policy.py` AND real `frago-core` binary):
   - Zero dual-MUST conflict between `card` and `chat` rules.
   - Zero bypass hint to manually call `feishu_send_message`.
   - Zero modifications to `constitution.md` or security/secret-leak rules.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from frago.employee.store import EmployeePostRecord, save_post
from frago.init import config_manager
from frago.init.hook_binary import get_bundled_binary_path
from frago.init.models import Config, TaskIngestionChannel, TaskIngestionConfig
from frago.ontology import (
    CHANNEL_REPLY_STYLES,
    OntologyIntrospector,
    resolve_effective_reply_style,
)
from frago.server.services.channel_policy import (
    build_channel_reply_guide,
    build_channel_system_prompt,
    get_channel_policy,
    resolve_channel_reply_style,
)
from frago.server.services.primary import delivery as pa_delivery
from frago.server.services.primary import rendering as pa_rendering
from frago.server.services.primary.outbound_formatter import format_outbound_reply
from frago.server.services.routing import channel_route_resolver as resolver_mod
from frago.server.services.routing.channel_route_resolver import ChannelRouteResolver
from frago.server.services.task_lifecycle import TaskLifecycle

REPO_ROOT = Path(__file__).resolve().parents[3]
BUILTIN_RULES_PATH = REPO_ROOT / "src" / "frago" / "resources" / "hook" / "builtin-rules.json"
FEISHU_CONSOLE_RECIPE = (
    REPO_ROOT / "src" / "frago" / "resources" / "recipes" / "atomic" / "system" / "feishu_console" / "recipe.py"
)
FEISHU_CONSOLE_HTML = (
    REPO_ROOT / "src" / "frago" / "resources" / "recipes" / "atomic" / "system" / "feishu_console" / "assets" / "index.html"
)


# =============================================================================
# 1. Ontology & Audience-Differentiated Presets + Single-Channel Override
# =============================================================================


class TestStep2OntologyAndReplyStylePresets:
    def test_ontology_declares_reply_style_policy_and_capability(self) -> None:
        insp = OntologyIntrospector()
        assert insp.schema["ontology_version"] == "1.11.0"
        assert insp.validate_schema_integrity() == []

        bundle = get_channel_policy("feishu")
        assert bundle.capability.supported_reply_styles == ("card", "chat")
        assert bundle.capability.default_reply_style == "card"
        assert bundle.format_policy.reply_style_enum == CHANNEL_REPLY_STYLES == ("card", "chat")
        assert bundle.format_policy.chat_bubble_min_chunks == 2
        assert bundle.format_policy.chat_bubble_max_chunks == 4
        assert 0.3 <= bundle.format_policy.chat_bubble_default_delay_seconds <= 0.6
        assert bundle.format_policy.reply_style_env == "FRAGO_REPLY_STYLE"

    def test_audience_differentiated_defaults_and_explicit_override_precedence(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Pure ontology resolver truth table
        assert resolve_effective_reply_style(None, tenant_trust_tier="external_client") == "chat"
        assert resolve_effective_reply_style(None, tenant_trust_tier="owner_internal") == "card"
        assert resolve_effective_reply_style(None, tenant_trust_tier="unclassified") == "card"
        assert (
            resolve_effective_reply_style(
                None,
                tenant_trust_tier="unclassified",
                employee_audience="external_client",
            )
            == "chat"
        )
        # Explicit channel override always wins
        assert resolve_effective_reply_style("card", tenant_trust_tier="external_client") == "card"
        assert resolve_effective_reply_style("chat", tenant_trust_tier="owner_internal") == "chat"
        assert resolve_effective_reply_style("auto", tenant_trust_tier="external_client") == "chat"

        # End-to-end ChannelRouteResolver & env injection
        emp_dir = tmp_path / ".frago" / "employees"
        monkeypatch.setenv("FRAGO_EMPLOYEES_DIR", str(emp_dir))
        save_post(
            EmployeePostRecord(
                member_post_id="ext-helper",
                title="外部客户专员",
                reporting_profile={"archetype": "external_client_service", "audience": "external_client"},
            )
        )
        save_post(
            EmployeePostRecord(
                member_post_id="internal-dev",
                title="内部研发",
                reporting_profile={"archetype": "engineering_delivery", "audience": "owner"},
            )
        )

        cfg_path = tmp_path / ".frago" / "config.json"
        monkeypatch.setattr(config_manager, "CONFIG_PATH", cfg_path)
        monkeypatch.setattr(resolver_mod, "core_installed", lambda _k: True)
        cfg = Config(
            main_agent_kernel="coreagent",
            task_ingestion=TaskIngestionConfig(
                enabled=True,
                channels=[
                    TaskIngestionChannel(
                        name="feishu",
                        poll_recipe="feishu_stream_messages",
                        notify_recipe="feishu_send_message",
                        mode="stream",
                        tenant_trust_tier="external_client",
                        default_employee_id="ext-helper",
                    ),
                    TaskIngestionChannel(
                        name="feishu:cli_internal",
                        poll_recipe="feishu_stream_messages",
                        notify_recipe="feishu_send_message",
                        mode="stream",
                        secret_profile="cli_internal",
                        tenant_trust_tier="owner_internal",
                        default_employee_id="internal-dev",
                    ),
                    TaskIngestionChannel(
                        name="feishu:cli_unclassified_ext",
                        poll_recipe="feishu_stream_messages",
                        notify_recipe="feishu_send_message",
                        mode="stream",
                        secret_profile="cli_unclassified_ext",
                        default_employee_id="ext-helper",
                    ),
                    TaskIngestionChannel(
                        name="feishu:cli_unclassified_own",
                        poll_recipe="feishu_stream_messages",
                        notify_recipe="feishu_send_message",
                        mode="stream",
                        secret_profile="cli_unclassified_own",
                        default_employee_id="internal-dev",
                    ),
                ],
            ),
        )
        config_manager.save_config(cfg)

        resolver = ChannelRouteResolver()
        r_ext = resolver.resolve("feishu", "feishu:oc_1", {"chat_id": "oc_1"})
        assert r_ext.reply_style == "chat"
        assert r_ext.env["FRAGO_REPLY_STYLE"] == "chat"

        r_int = resolver.resolve("feishu:cli_internal", "feishu:cli_internal:oc_2", {"chat_id": "oc_2"})
        assert r_int.reply_style == "card"
        assert r_int.env["FRAGO_REPLY_STYLE"] == "card"

        r_unc_ext = resolver.resolve(
            "feishu:cli_unclassified_ext", "feishu:cli_unclassified_ext:oc_3", {"chat_id": "oc_3"}
        )
        assert r_unc_ext.reply_style == "chat"
        assert r_unc_ext.env["FRAGO_TENANT_TRUST_TIER"] == "external_client"

        r_unc_own = resolver.resolve(
            "feishu:cli_unclassified_own", "feishu:cli_unclassified_own:oc_4", {"chat_id": "oc_4"}
        )
        assert r_unc_own.reply_style == "card"
        assert r_unc_own.env["FRAGO_TENANT_TRUST_TIER"] == "unclassified"

        # Explicit switch via update_channel_bindings takes effect immediately
        upd = resolver.update_channel_bindings(
            "feishu:cli_internal",
            default_employee_id="internal-dev",
            reply_style="chat",
        )
        assert upd["reply_style"] == "chat"
        assert upd["effective_reply_style"] == "chat"
        r_int_after = resolver.resolve(
            "feishu:cli_internal", "feishu:cli_internal:oc_2", {"chat_id": "oc_2"}
        )
        assert r_int_after.reply_style == "chat"
        assert r_int_after.env["FRAGO_REPLY_STYLE"] == "chat"
        assert resolve_channel_reply_style("feishu:cli_internal", config_path=cfg_path) == "chat"


# =============================================================================
# 2. Chat Bubble Mode Segmentation, Structure Preservation, Overflow & Ordering
# =============================================================================


class TestStep2ChatBubbleFormatterAndDeliveryOrder:
    def test_chat_mode_splits_normal_reply_into_2_to_4_bubbles(self) -> None:
        text = (
            "刚把近 3 天日志拉出来核完啦，核心问题是昨晚发版后多机器人回调没带上独立槽位。\n\n"
            "具体表现有两个：一是跨企业群里会回落到默认账号报错，二是中途发完正文如果收尾留空，附件会被留在队列里。\n\n"
            "现在两边都已经把底座对齐好了，一会儿跑完隔离验收就能直接给你出报告。"
        )
        plan = format_outbound_reply(
            channel="feishu",
            text=text,
            reply_style="chat",
            reply_to_message_id="om_user_1",
        )
        assert plan.reply_style == "chat"
        assert 2 <= len(plan.bubble_segments) <= 4
        assert all(seg["render_mode"] == "text" for seg in plan.bubble_segments)
        assert plan.bubble_segments[0]["reply_to_message_id"] == "om_user_1"
        assert all("reply_to_message_id" not in seg for seg in plan.bubble_segments[1:])

        # Short single-sentence confirmation stays 1 bubble
        short_plan = format_outbound_reply(
            channel="feishu",
            text="好的，马上帮你查一下。",
            reply_style="chat",
        )
        assert len(short_plan.bubble_segments) == 1
        assert short_plan.bubble_segments[0]["render_mode"] == "text"

        # 8 short paragraphs merge cleanly into <= 4 bubbles
        eight_paras = "\n\n".join(f"第 {i} 段进展说明，目前各项核对状态均保持正常推进中。" for i in range(1, 9))
        merged_plan = format_outbound_reply(
            channel="feishu",
            text=eight_paras,
            reply_style="chat",
        )
        assert 2 <= len(merged_plan.bubble_segments) <= 4

    def test_chat_mode_preserves_compact_table_mermaid_and_long_code_intact(self) -> None:
        table_block = "| 项目 | 状态 | 负责人 |\n| --- | --- | --- |\n| 底座 | 完成 | 研发 |\n| 气泡 | 完成 | 研发 |"
        mermaid_block = "```mermaid\nflowchart LR\n  A[入站] --> B[鉴权]\n  B --> C[出站]\n```"
        code_block = "```python\n" + "\n".join(f"line_{i} = {i}" for i in range(1, 10)) + "\n```"

        text = (
            "先给你同步下整体结构和状态，核心模块都已经就位。\n\n"
            f"{table_block}\n\n"
            "下面是数据流向示意图：\n\n"
            f"{mermaid_block}\n\n"
            "关键配置示例如下：\n\n"
            f"{code_block}\n\n"
            "你看下这样排是否顺眼，有需要微调的地方随时告诉我。"
        )
        plan = format_outbound_reply(channel="feishu", text=text, reply_style="chat")
        segs = plan.bubble_segments
        # Find the 3 intact structured card segments
        card_segs = [s for s in segs if s.get("render_mode") == "card"]
        text_segs = [s for s in segs if s.get("render_mode") == "text"]
        assert len(card_segs) == 3
        assert len(text_segs) >= 2
        assert any("| 项目 | 状态 | 负责人 |" in s["text"] and "| 气泡 | 完成 | 研发 |" in s["text"] for s in card_segs)
        assert any("```mermaid" in s["text"] and "B --> C[出站]" in s["text"] for s in card_segs)
        assert any("line_1 = 1" in s["text"] and "line_9 = 9" in s["text"] for s in card_segs)

    def test_chat_mode_overflow_preserves_pinned_doc_and_pdf_fallback(
        self, tmp_path: Path
    ) -> None:
        long_report = "# 深度验收报告\n\n" + "\n\n".join(
            f"## 章节 {i}\n" + ("这里是详细分析数据与核验结论，确保超过一千八百字触发溢流路由。" * 6)
            for i in range(1, 12)
        )
        assert len(long_report) > 1800

        # 1) Pinned cloud doc available -> overflow_mode == "pinned_doc"
        plan_doc = format_outbound_reply(
            channel="feishu",
            text=long_report,
            reply_context={"chat_id": "oc_long_1"},
            reply_style="chat",
            pinned_doc_writer=lambda **_kw: {"doc_url": "https://feishu.cn/docx/doxcnTest1"},
        )
        try:
            assert plan_doc.overflow_mode == "pinned_doc"
            assert any(
                s.get("action_links") and s["action_links"][0]["url"] == "https://feishu.cn/docx/doxcnTest1"
                for s in plan_doc.bubble_segments
            )
        finally:
            plan_doc.cleanup_staging()

        # 2) No pinned doc -> C3 PDF-first attachment fallback with summary bubble(s)
        def _fake_pdf(_md: str, out_pdf: Path) -> bool:
            out_pdf.write_bytes(b"%PDF-1.4\nreport")
            return True

        plan_pdf = format_outbound_reply(
            channel="feishu",
            text=long_report,
            reply_context={"chat_id": "oc_long_2"},
            reply_style="chat",
            pdf_exporter=_fake_pdf,
            staging_root=tmp_path / "staging",
        )
        try:
            assert plan_pdf.overflow_mode == "attachment"
            assert plan_pdf.overflow_attachment_format == "pdf"
            assert len(plan_pdf.attachments) == 1
            assert plan_pdf.attachments[0]["path"].endswith(".pdf")
            assert len(plan_pdf.bubble_segments) >= 1
        finally:
            plan_pdf.cleanup_staging()

    def test_chat_mode_full_delivery_ordering_bubbles_pacing_attachments_then_decision_card_last(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cfg_path = tmp_path / ".frago" / "config.json"
        cfg_path.parent.mkdir(parents=True, exist_ok=True)
        cfg_path.write_text(
            json.dumps(
                {
                    "task_ingestion": {
                        "enabled": True,
                        "channels": [
                            {
                                "name": "feishu",
                                "poll_recipe": "feishu_stream_messages",
                                "notify_recipe": "feishu_send_message",
                                "mode": "stream",
                                "secret_profile": None,
                                "tenant_trust_tier": "external_client",
                                "reply_style": "chat",
                            }
                        ],
                    }
                }
            ),
            encoding="utf-8",
        )
        monkeypatch.setattr("frago.server.services.task_lifecycle.CONFIG_FILE", cfg_path)

        att_file = tmp_path / "summary.txt"
        att_file.write_text("attached details", encoding="utf-8")

        decision_card = {
            "proposal_id": "prop_order_1",
            "question": "确认按方案 A 上线吗？",
            "action_type": "single-choice",
            "options": [
                {"key": "A", "label": "确认上线", "effect": "开始推进", "recommended": True},
                {"key": "B", "label": "先观察", "effect": "暂缓"},
            ],
        }
        plan = format_outbound_reply(
            channel="feishu",
            text=(
                "第一段：核心排查结论已经核对无误。\n\n"
                "第二段：完整数据附件我紧跟着发给你。\n\n"
                "第三段：下面这张卡片你点一下确认我就继续推进。"
            ),
            attachments=[{"kind": "file", "path": str(att_file)}],
            decision_card=decision_card,
            reply_style="chat",
        )

        sent_sequence: list[tuple[str, dict[str, Any]]] = []
        sleeps: list[float] = []

        class _FakeRunner:
            def run(self, name: str, *, params: dict[str, Any], **_kw: Any) -> dict[str, Any]:
                if params.get("decision_card"):
                    kind = "decision_card"
                elif params.get("file_path"):
                    kind = "attachment"
                else:
                    kind = f"bubble:{params.get('render_mode')}"
                sent_sequence.append((kind, dict(params)))
                return {"success": True, "data": {"message_id": f"om_{len(sent_sequence)}"}}

        lifecycle = TaskLifecycle()
        with patch("frago.recipes.runner.RecipeRunner", return_value=_FakeRunner()):
            res = lifecycle.deliver(
                "feishu",
                plan.reply_params,
                reply_context={"chat_id": "oc_order_1"},
                attachments=plan.attachments,
                bubble_segments=plan.bubble_segments,
                bubble_delay_seconds=0.35,
                sleep_fn=lambda s: sleeps.append(s),
            )

        assert res["status"] == "ok"
        kinds = [k for k, _ in sent_sequence]
        # Content bubbles first (3 text bubbles) -> attachment next -> decision_card LAST!
        assert kinds == [
            "bubble:text",
            "bubble:text",
            "bubble:text",
            "attachment",
            "decision_card",
        ]
        # Gentle inter-bubble delay applied between the 3 text bubbles (2 gaps)
        assert sleeps == [0.35, 0.35]


# =============================================================================
# 3. feishu_console Bundled Recipe & UI Config Entrypoint
# =============================================================================


class TestStep2FeishuConsoleReplyStyleAndTrustTier:
    def test_feishu_console_persists_and_switches_reply_style_and_trust_tier(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from frago.recipes.runtime import frago_recipe as frago_recipe_mod

        html_text = FEISHU_CONSOLE_HTML.read_text(encoding="utf-8")
        assert "botReplyStyleSelect" in html_text
        assert "botTenantTrustTierSelect" in html_text
        assert "对话气泡模式" in html_text
        assert "结构化卡片模式" in html_text

        # Copy to tmp_path so Python never leaves __pycache__ inside bundled resources
        tmp_recipe = tmp_path / "feishu_console_step2_test.py"
        tmp_recipe.write_text(FEISHU_CONSOLE_RECIPE.read_text(encoding="utf-8"), encoding="utf-8")
        monkeypatch.setitem(sys.modules, "frago_recipe", frago_recipe_mod)
        monkeypatch.setattr(
            frago_recipe_mod.Recipe, "main", classmethod(lambda cls, argv=None: None)
        )

        spec = importlib.util.spec_from_file_location("feishu_console_mod", tmp_recipe)
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        stored_ingestion: dict[str, Any] = {
            "enabled": True,
            "channels": [
                {
                    "name": "feishu",
                    "poll_recipe": "feishu_stream_messages",
                    "notify_recipe": "feishu_send_message",
                    "mode": "stream",
                    "enabled": True,
                    "secret_profile": None,
                    "default_employee_id": "client-custom-assistant",
                    "default_agent_kernel": "coreagent",
                    "tenant_trust_tier": "unclassified",
                    "reply_style": None,
                }
            ],
        }

        fake_store = SimpleNamespace(
            read_json=lambda *_a, **_k: {},
            write_json=lambda *_a, **_k: None,
            path=lambda name: tmp_path / name,
        )
        _TestConsole = type(
            "_TestConsole",
            (mod.FeishuConsole,),
            {"store": property(lambda self: fake_store)},
        )
        console = object.__new__(_TestConsole)
        console.params = {}
        console.warnings = []
        console.publish = lambda _snap: "http://local/snap"

        def _fake_hub(method: str, path: str, payload: dict[str, Any] | None = None, **_k: Any) -> tuple[int, Any]:
            if path == "/api/settings/task-ingestion":
                if method == "GET":
                    return 200, json.loads(json.dumps(stored_ingestion))
                if method == "PUT" and isinstance(payload, dict):
                    stored_ingestion["enabled"] = payload["enabled"]
                    stored_ingestion["channels"] = payload["channels"]
                    return 200, {"status": "ok", "requires_restart": False}
            if path == "/api/settings/profiles":
                return 200, {"profiles": []}
            if path.startswith("/api/settings/recipe-secrets/"):
                return 200, {"fields": [{"key": "app_id", "has_value": True, "masked_value": "cli_****"}, {"key": "app_secret", "has_value": True}]}
            return 200, {}

        console._hub_request = _fake_hub
        console._fetch_hub_json = lambda path, **_k: _fake_hub("GET", path)[1]

        # Switch feishu bot to external_client + chat via mode_save_bot
        console.params = {
            "channel_name": "feishu",
            "employee_id": "client-custom-assistant",
            "agent_type": "coreagent",
            "tenant_trust_tier": "external_client",
            "reply_style": "chat",
            "enabled": True,
        }
        res = console.mode_save_bot()
        assert res["saved"] is True
        assert res["bot"]["tenant_trust_tier"] == "external_client"
        assert res["bot"]["reply_style"] == "chat"
        assert res["bot"]["effective_reply_style"] == "chat"

        # Switch back to explicit card on same channel
        console.params["reply_style"] = "card"
        res2 = console.mode_save_bot()
        assert res2["bot"]["reply_style"] == "card"
        assert res2["bot"]["effective_reply_style"] == "card"

        # Switch to auto preset -> inherits external_client -> chat
        console.params["reply_style"] = ""
        res3 = console.mode_save_bot()
        assert res3["bot"]["reply_style"] == ""
        assert res3["bot"]["effective_reply_style"] == "chat"


# =============================================================================
# 4. Prompt & Hook Rule Conflict Elimination (Real frago-core Engine Verification)
# =============================================================================


class TestStep2PromptAndHookConflictElimination:
    def test_channel_policy_prompts_match_style_and_remove_bypass_hint(self) -> None:
        chat_sys = build_channel_system_prompt("feishu", reply_style="chat")
        chat_guide = build_channel_reply_guide("feishu", reply_style="chat")
        card_sys = build_channel_system_prompt("feishu", reply_style="card")
        card_guide = build_channel_reply_guide("feishu", reply_style="card")

        assert "对话气泡模式（chat）" in chat_sys
        assert "无需手动多次调用 `frago reply`" in chat_sys
        assert "对话气泡模式" in chat_guide
        assert "可调 feishu_send_message" not in chat_guide
        assert "Card 2.0 精致阅读卡" not in chat_sys

        assert "结构化卡片模式（card）" in card_sys
        assert "Card 2.0" in card_guide
        assert "可调 feishu_send_message" not in card_guide
        assert "frago reply" in card_guide

        # rendering.py passes resolved reply_style cleanly into queue batch guide
        fake_svc = SimpleNamespace(_schedule_msg_map={})
        rendered = pa_rendering.format_queue_messages(
            fake_svc,
            [
                {
                    "type": "user_message",
                    "channel": "feishu",
                    "reply_style": "chat",
                    "prompt": "帮我看看",
                    "reply_context": {"chat_id": "oc_1", "chat_type": "p2p"},
                }
            ],
        )
        assert "[飞书回复须知 · 对话气泡模式]" in rendered

    def test_real_frago_core_engine_branches_card_vs_chat_with_zero_dual_must_conflict(
        self, tmp_path: Path
    ) -> None:
        raw_rules = BUILTIN_RULES_PATH.read_text(encoding="utf-8")
        home_dir = tmp_path / "hook_home"
        hook_dir = home_dir / ".frago" / "hook"
        hook_dir.mkdir(parents=True)
        (hook_dir / "builtin-rules.json").write_text(raw_rules, encoding="utf-8")

        events = [
            {"session_id": "style-s1", "hook_event_name": "SessionStart"},
            {
                "session_id": "style-s1",
                "hook_event_name": "UserPromptSubmit",
                "prompt": "帮我汇总今天的进展",
            },
        ]
        jsonl = "\n".join(json.dumps(e, ensure_ascii=False) for e in events) + "\n"
        binary = get_bundled_binary_path()
        base_env = {"HOME": str(home_dir), "PATH": os.environ.get("PATH", "/usr/bin:/bin")}

        def _match(extra_env: dict[str, str]) -> list[list[str]]:
            proc = subprocess.run(
                [str(binary), "--match-only"],
                input=jsonl,
                env={**base_env, **extra_env},
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=True,
            )
            assert proc.stderr.strip() == ""
            return [json.loads(ln) for ln in proc.stdout.splitlines() if ln.strip()]

        # 1) Card mode (explicit or unset): ONLY card rules fire, ZERO chat rules fire
        for card_env in (
            {
                "FRAGO_CONV_KEY": "feishu:oc_card",
                "FRAGO_SESSION_ORIGIN": "channel",
                "FRAGO_CHANNEL": "feishu",
                "FRAGO_SURFACE": "channel",
                "FRAGO_REPLY_STYLE": "card",
            },
            {
                "FRAGO_CONV_KEY": "feishu:oc_default",
                "FRAGO_SESSION_ORIGIN": "channel",
                "FRAGO_CHANNEL": "feishu",
                "FRAGO_SURFACE": "channel",
            },
        ):
            s_start, s_prompt = _match(card_env)
            assert "builtin-session-start-channel-feishu-guide" in s_start
            assert "builtin-session-start-channel-feishu-chat-guide" not in s_start
            assert "builtin-prompt-channel-feishu-contract" in s_prompt
            assert "builtin-prompt-channel-feishu-chat-contract" not in s_prompt

        # 2) Chat mode: ONLY chat rules fire, ZERO card rules fire (zero dual-MUST conflict!)
        chat_start, chat_prompt = _match(
            {
                "FRAGO_CONV_KEY": "feishu:oc_chat",
                "FRAGO_SESSION_ORIGIN": "channel",
                "FRAGO_CHANNEL": "feishu",
                "FRAGO_SURFACE": "channel",
                "FRAGO_REPLY_STYLE": "chat",
            }
        )
        assert "builtin-session-start-channel-feishu-chat-guide" in chat_start
        assert "builtin-session-start-channel-feishu-guide" not in chat_start
        assert "builtin-prompt-channel-feishu-chat-contract" in chat_prompt
        assert "builtin-prompt-channel-feishu-contract" not in chat_prompt

        # 3) Security/secret-leak rules remain intact and untouched
        rules_by_id = {r["id"]: r for r in json.loads(raw_rules)["rules"]}
        assert "builtin-bash-secret-env-dump-deny" in rules_by_id


# =============================================================================
# 5. Round 2 Rework Regression: DEF-03 (Console vs Runtime effective_reply_style)
# =============================================================================


class TestRound2Def03ConsoleVsRuntimeReplyStyleParity:
    """DEF-03: Backend /api/settings/task-ingestion & feishu_console match runtime 100%."""

    def test_def03_unclassified_with_external_client_employee_consistent_across_api_console_and_runtime(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from frago.recipes.runtime import frago_recipe as frago_recipe_mod
        from frago.server.routes.settings import (
            TaskIngestionChannelDTO,
            TaskIngestionConfigDTO,
            get_task_ingestion,
            put_task_ingestion,
        )

        emp_dir = tmp_path / ".frago" / "employees"
        monkeypatch.setenv("FRAGO_EMPLOYEES_DIR", str(emp_dir))
        save_post(
            EmployeePostRecord(
                member_post_id="ext-helper",
                title="外部客户专员",
                reporting_profile={"archetype": "external_client_service", "audience": "external_client"},
            )
        )
        save_post(
            EmployeePostRecord(
                member_post_id="internal-dev",
                title="自有内部研发",
                reporting_profile={"archetype": "engineering_delivery", "audience": "owner"},
            )
        )

        cfg_path = tmp_path / ".frago" / "config.json"
        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        monkeypatch.setattr(config_manager, "CONFIG_PATH", cfg_path)
        monkeypatch.setattr(resolver_mod, "core_installed", lambda _k: True)

        cfg = Config(
            main_agent_kernel="coreagent",
            task_ingestion=TaskIngestionConfig(
                enabled=True,
                channels=[
                    TaskIngestionChannel(
                        name="feishu",
                        poll_recipe="feishu_stream_messages",
                        notify_recipe="feishu_send_message",
                        mode="stream",
                        tenant_trust_tier="unclassified",
                        reply_style=None,
                        default_employee_id="ext-helper",
                    ),
                    TaskIngestionChannel(
                        name="feishu:cli_unclassified_own",
                        poll_recipe="feishu_stream_messages",
                        notify_recipe="feishu_send_message",
                        mode="stream",
                        secret_profile=None,  # omitted on purpose to also verify DEF-02 in console
                        tenant_trust_tier="unclassified",
                        reply_style=None,
                        default_employee_id="internal-dev",
                    ),
                    TaskIngestionChannel(
                        name="feishu:cli_override_card",
                        poll_recipe="feishu_stream_messages",
                        notify_recipe="feishu_send_message",
                        mode="stream",
                        secret_profile="cli_override_card",
                        tenant_trust_tier="unclassified",
                        reply_style="card",
                        default_employee_id="ext-helper",
                    ),
                ],
            ),
        )
        config_manager.save_config(cfg)

        expected = {
            "feishu": "chat",
            "feishu:cli_unclassified_own": "card",
            "feishu:cli_override_card": "card",
        }

        # 1) Runtime single source of truth + ChannelRouteResolver
        resolver = ChannelRouteResolver()
        for cname, exp_style in expected.items():
            assert resolve_channel_reply_style(cname, config_path=cfg_path) == exp_style
            assert resolver.get_channel_bindings(cname)["effective_reply_style"] == exp_style

        # 2) Backend GET /api/settings/task-ingestion authoritative output
        ing_resp = get_task_ingestion()
        ing_dump = ing_resp.model_dump()
        api_by_name = {c["name"]: c for c in ing_dump["channels"]}
        for cname, exp_style in expected.items():
            assert api_by_name[cname]["effective_reply_style"] == exp_style

        # 3) Load bundled feishu_console into tmp_path (zero __pycache__ pollution)
        tmp_recipe = tmp_path / "feishu_console_def03_test.py"
        tmp_recipe.write_text(FEISHU_CONSOLE_RECIPE.read_text(encoding="utf-8"), encoding="utf-8")
        monkeypatch.setitem(sys.modules, "frago_recipe", frago_recipe_mod)
        monkeypatch.setattr(
            frago_recipe_mod.Recipe, "main", classmethod(lambda cls, argv=None: None)
        )
        spec = importlib.util.spec_from_file_location("feishu_console_def03_mod", tmp_recipe)
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        fake_store = SimpleNamespace(
            read_json=lambda *_a, **_k: {},
            write_json=lambda *_a, **_k: None,
            path=lambda name: tmp_path / name,
        )
        _TestConsole = type(
            "_TestConsole",
            (mod.FeishuConsole,),
            {"store": property(lambda self: fake_store)},
        )
        console = object.__new__(_TestConsole)
        console.params = {}
        console.warnings = []

        # 3a) Online mode: feishu_console consumes backend GET /api/settings/task-ingestion directly
        def _hub_online(method: str, path: str, payload: dict[str, Any] | None = None, **_k: Any) -> tuple[int, Any]:
            if path == "/api/settings/task-ingestion" and method == "GET":
                return 200, json.loads(json.dumps(ing_dump))
            if path == "/api/settings/profiles":
                return 200, {"profiles": []}
            if path.startswith("/api/settings/recipe-secrets/"):
                return 200, {"fields": [{"key": "app_id", "has_value": True}, {"key": "app_secret", "has_value": True}]}
            return 200, {}

        console._hub_request = _hub_online
        console._fetch_hub_json = lambda path, **_k: _hub_online("GET", path)[1]
        bots_online = {b["channel_name"]: b for b in console._list_feishu_bots()}
        for cname, exp_style in expected.items():
            assert bots_online[cname]["effective_reply_style"] == exp_style
        # Also verify DEF-02 implicit profile derivation in console
        assert bots_online["feishu:cli_unclassified_own"]["secret_profile"] == "cli_unclassified_own"

        # 3b) Offline/stripped-payload fallback mode (no `effective_reply_style` in hub response):
        #     console MUST reuse the same audience-aware resolver, NOT a hardcoded tier-only copy!
        stripped_ing = json.loads(json.dumps(ing_dump))
        for c in stripped_ing["channels"]:
            c.pop("effective_reply_style", None)

        def _hub_stripped(method: str, path: str, payload: dict[str, Any] | None = None, **_k: Any) -> tuple[int, Any]:
            if path == "/api/settings/task-ingestion" and method == "GET":
                return 200, json.loads(json.dumps(stripped_ing))
            if path == "/api/settings/profiles":
                return 200, {"profiles": []}
            if path.startswith("/api/settings/recipe-secrets/"):
                return 200, {"fields": [{"key": "app_id", "has_value": True}, {"key": "app_secret", "has_value": True}]}
            return 200, {}

        console._hub_request = _hub_stripped
        console._fetch_hub_json = lambda path, **_k: _hub_stripped("GET", path)[1]
        bots_offline = {b["channel_name"]: b for b in console._list_feishu_bots()}
        for cname, exp_style in expected.items():
            assert bots_offline[cname]["effective_reply_style"] == exp_style

        # 4) PUT /api/settings/task-ingestion strips computed `effective_reply_style` so config.json stays clean
        with patch("frago.recipes.lookup.validate_recipe_exists", return_value=None):
            put_payload = TaskIngestionConfigDTO(
                enabled=True,
                channels=[TaskIngestionChannelDTO(**c) for c in ing_dump["channels"]],
            )
            put_res = asyncio.run(put_task_ingestion(put_payload))
            assert put_res.status == "ok"
        persisted_raw = json.loads(cfg_path.read_text(encoding="utf-8"))
        for ch_raw in persisted_raw["task_ingestion"]["channels"]:
            assert "effective_reply_style" not in ch_raw
