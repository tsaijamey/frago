"""Unit tests for PM-RELEASE-20270102-FEISHU-GROUP-ROSTER-1:

1. Ontology ``ChannelDeliveryFormatPolicy.group_context_policy`` strongly-typed parsing
2. Inbound ``feishu_pool`` paginated chat_members, cache-miss fallback/debounced refresh,
   bot mention discovery, and ``sender_type == 'app'`` anti-loop guard
3. Batch-top deduplicated ``[本群成员]`` header, per-message ``[当前说话人]`` & mandatory
   ``[群聊回复硬规则]`` (with 1v1 p2p unaffected and no-permission graceful degradation)
4. Outbound deterministic ``<at>`` tag compilation across ``plain_text``, ``card_v2``,
   ``rich_post``, and ``chat`` bubble splitting (never tearing ``<at>`` tags; preserving
   code blocks)
5. Bundled ``feishu_send_message`` and ``feishu_stream_messages`` v2.4.0 parity
"""

from __future__ import annotations

import asyncio
import sys
import types
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from frago.channels.feishu_at import (
    compile_feishu_at_tags,
    feishu_visual_text_len,
    protect_feishu_at_tags,
    restore_feishu_at_tags,
)
from frago.server.services.channel_policy import (
    clear_channel_policy_cache,
    get_channel_policy,
)
from frago.server.services.ingestion.feishu_pool import FeishuChannelConnection
from frago.server.services.ingestion.scheduler import ChannelConfig
from frago.server.services.primary.outbound_formatter import (
    OverflowRouter,
    _split_prose_into_chat_bubbles,
)
from frago.server.services.primary.rendering import format_queue_messages

_REPO_ROOT = Path(__file__).resolve().parents[3]


def _load_bundled_recipe_module(recipe_name: str, mod_name: str):
    runtime_str = str(_REPO_ROOT / "src" / "frago" / "recipes" / "runtime")
    if runtime_str not in sys.path:
        sys.path.insert(0, runtime_str)
    prev_dont_write = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        import frago_recipe

        path = (
            _REPO_ROOT
            / "src"
            / "frago"
            / "resources"
            / "recipes"
            / "atomic"
            / "system"
            / recipe_name
            / "recipe.py"
        )
        mod = types.ModuleType(mod_name)
        mod.__file__ = str(path)
        code = compile(path.read_text(encoding="utf-8"), str(path), "exec")
        with patch.object(frago_recipe.Recipe, "main", classmethod(lambda cls, argv=None: None)):
            exec(code, mod.__dict__)
        return mod
    finally:
        sys.dont_write_bytecode = prev_dont_write


# ── 1. Ontology group_context_policy ─────────────────────────────────────────


def test_ontology_group_context_policy_strongly_typed():
    clear_channel_policy_cache()
    bundle = get_channel_policy("feishu:cli_aba5fc84cff8dbcd")
    pol = bundle.format_policy

    assert pol.group_context_enabled_for("feishu") is True
    assert pol.group_context_enabled_for("feishu:cli_xxx") is True
    assert pol.group_context_enabled_for("slack") is False
    assert pol.group_inject_sender_identity is True
    assert pol.group_inject_roster is True
    assert pol.group_roster_placement == "batch_top_dedup_by_chat"
    assert pol.group_roster_max_entries == 50
    assert pol.group_roster_cache_ttl_seconds == 600.0
    assert pol.group_roster_miss_ttl_seconds == 300.0
    assert pol.group_roster_max_pages == 5
    assert pol.group_require_at_sender is True
    assert pol.p2p_require_at_sender is False
    assert pol.group_degrade_without_permission == "id_only"
    assert pol.group_ignore_app_sender_inbound is True


# ── 2. Outbound <at> compiler & chat-bubble split guard ──────────────────────


def test_compile_feishu_at_tags_across_formats_and_code_blocks():
    src = (
        '<at user_id="ou_50163e43de5639cce221ece1d5fc9397">蔡佳</at> '
        '请看进展，另同步 <at user_id="ou_7fd7348c97128acb9aa2c148548ae021">frago云端运维</at>。\n'
        '示例保持原样：`<at user_id="ou_example">示例</at>`\n'
        '```xml\n<at user_id="ou_codeblock">代码块</at>\n```'
    )

    card_out = compile_feishu_at_tags(src, "card_v2")
    assert "<at id=ou_50163e43de5639cce221ece1d5fc9397></at>" in card_out
    assert "<at id=ou_7fd7348c97128acb9aa2c148548ae021></at>" in card_out
    assert '`<at user_id="ou_example">示例</at>`' in card_out
    assert '<at user_id="ou_codeblock">代码块</at>' in card_out

    post_out = compile_feishu_at_tags(src, "rich_post")
    assert "<at id=ou_50163e43de5639cce221ece1d5fc9397></at>" in post_out
    assert "<at id=ou_7fd7348c97128acb9aa2c148548ae021></at>" in post_out

    # Round-trip from card syntax back to plain_text
    plain_from_card = compile_feishu_at_tags(
        "<at id=ou_50163e43de5639cce221ece1d5fc9397></at> 收到", "plain_text"
    )
    assert plain_from_card == '<at user_id="ou_50163e43de5639cce221ece1d5fc9397"></at> 收到'

    plain_from_text = compile_feishu_at_tags(src, "plain_text")
    assert '<at user_id="ou_50163e43de5639cce221ece1d5fc9397">蔡佳</at>' in plain_from_text


def test_visual_len_keeps_short_at_confirmation_tier0_plain_text():
    msg = '<at user_id="ou_50163e43de5639cce221ece1d5fc9397">蔡佳</at> 已收到，正在核查并将在完成后第一时间回复你。'
    # Raw length is ~80 chars, visual length is ~26 chars
    assert feishu_visual_text_len(msg) < 40
    plan = OverflowRouter.route(channel="feishu:cli_test", text=msg)
    assert plan.requested_format == "plain_text"
    assert plan.reply_params["render_mode"] == "text"
    assert '<at user_id="ou_50163e43de5639cce221ece1d5fc9397">蔡佳</at>' in plan.reply_params["text"]

    # Even with two <at> tags (raw > 120 chars, visual < 120 chars), stays Tier-0 plain_text
    two_ats = (
        '<at user_id="ou_50163e43de5639cce221ece1d5fc9397">蔡佳</at> '
        '<at user_id="ou_7fd7348c97128acb9aa2c148548ae021">frago云端运维</at> '
        "1.5.178 已发版完成。"
    )
    assert len(two_ats) > 120
    assert feishu_visual_text_len(two_ats) < 50
    plan2 = OverflowRouter.route(channel="feishu:cli_test", text=two_ats)
    assert plan2.requested_format == "plain_text"
    assert '<at user_id="ou_50163e43de5639cce221ece1d5fc9397">蔡佳</at>' in plan2.reply_params["text"]


def test_card_v2_route_compiles_at_tags_in_body_and_collapsible():
    md = (
        '<at user_id="ou_50163e43de5639cce221ece1d5fc9397">蔡佳</at> **发版完成**\n\n'
        "- 版本号：1.5.178\n"
        "- 同步：<at user_id=\"ou_7fd7348c97128acb9aa2c148548ae021\">frago云端运维</at>\n\n"
        "## 技术细节\n"
        "详情联系 <at user_id=\"ou_50163e43de5639cce221ece1d5fc9397\">蔡佳</at>。"
    )
    plan = OverflowRouter.route(channel="feishu:cli_test", text=md)
    assert plan.requested_format == "card_v2"
    assert "<at id=ou_50163e43de5639cce221ece1d5fc9397></at>" in plan.reply_params["text"]
    assert "<at id=ou_7fd7348c97128acb9aa2c148548ae021></at>" in plan.reply_params["text"]
    assert 'user_id="' not in plan.reply_params["text"]
    for sec in plan.reply_params.get("collapsible_sections") or []:
        assert 'user_id="' not in sec["content"]
        assert "<at id=ou_50163e43de5639cce221ece1d5fc9397></at>" in sec["content"]


def test_chat_bubble_split_never_tears_at_tag_and_preserves_leading_at():
    long_prose = (
        '<at user_id="ou_50163e43de5639cce221ece1d5fc9397">蔡佳</at> '
        "第一段说明进展已经全部核验通过，各项单测和本体校验均已就绪，没有残留改动。"
        "第二段补充一下跨机基线已经对齐，同步通知 "
        '<at user_id="ou_7fd7348c97128acb9aa2c148548ae021">frago云端运维</at> 准备拉取最新版本。'
        "第三段说明发版后会给出完整实网回读链接，确保每台机器都能顺利切到最新稳定版本。"
    )
    bubbles = _split_prose_into_chat_bubbles(
        long_prose, min_chunks=2, max_chunks=4, target_max_chars=70, short_single_max_chars=50
    )
    assert len(bubbles) >= 2
    assert bubbles[0].startswith('<at user_id="ou_50163e43de5639cce221ece1d5fc9397">蔡佳</at>')
    # Every bubble has balanced <at ...>...</at> tags
    for b in bubbles:
        assert b.count("<at ") == b.count("</at>")
    # Full chat route compiles text bubbles to plain_text syntax and structured card blocks to card_v2
    chat_with_table = (
        long_prose
        + "\n\n| 项 | 负责人 |\n|---|---|\n| 升级 | <at user_id=\"ou_7fd7348c97128acb9aa2c148548ae021\">frago云端运维</at> |"
    )
    plan = OverflowRouter.route(channel="feishu:cli_test", text=chat_with_table, reply_style="chat")
    assert plan.reply_style == "chat"
    text_segs = [s for s in plan.bubble_segments if s.get("render_mode") == "text"]
    card_segs = [s for s in plan.bubble_segments if s.get("render_mode") == "card"]
    assert text_segs and text_segs[0]["text"].startswith('<at user_id="ou_50163e43de5639cce221ece1d5fc9397">蔡佳</at>')
    assert card_segs and "<at id=ou_7fd7348c97128acb9aa2c148548ae021></at>" in card_segs[0]["text"]


def test_protect_and_restore_feishu_at_tags_roundtrip():
    raw = '<at user_id="ou_abc12345">张三</at> 你好！'
    prot, mapping = protect_feishu_at_tags(raw)
    assert "<at" not in prot
    assert restore_feishu_at_tags(prot, mapping) == raw


# ── 3. Queue message rendering (batch-top roster dedup + per-msg speaker & rule) ──


def test_rendering_group_batch_dedups_roster_and_keeps_per_message_speaker():
    svc = SimpleNamespace(_schedule_msg_map={})
    roster = [
        {"open_id": "ou_user_a", "name": "蔡佳", "role": "member"},
        {"open_id": "ou_user_b", "name": "王五", "role": "member"},
        {"open_id": "ou_bot_ops", "name": "frago云端运维", "role": "bot"},
    ]
    msgs = [
        {
            "type": "user_message",
            "channel": "feishu:cli_test",
            "channel_message_id": "om_1",
            "received_at": "2027-01-02 11:30:00",
            "prompt": "查一下状态",
            "reply_context": {
                "chat_id": "oc_group1",
                "chat_name": "跨机协作群",
                "chat_type": "group",
                "secret_profile": "cli_test",
                "sender_id": "ou_user_a",
                "sender_name": "蔡佳",
                "chat_members": roster,
                "chat_member_total": 3,
            },
        },
        {
            "type": "user_message",
            "channel": "feishu:cli_test",
            "channel_message_id": "om_2",
            "received_at": "2027-01-02 11:30:05",
            "prompt": "顺便发版",
            "reply_context": {
                "chat_id": "oc_group1",
                "chat_name": "跨机协作群",
                "chat_type": "group",
                "secret_profile": "cli_test",
                "sender_id": "ou_user_b",
                "sender_name": "",  # missing name -> graceful degradation
                "chat_members": roster,
                "chat_member_total": 3,
            },
        },
    ]
    rendered = format_queue_messages(svc, msgs)

    # Roster header appears ONCE at batch top, not repeated per message
    assert rendered.count("[本群成员] 跨机协作群") == 1
    assert "蔡佳 (open_id: ou_user_a)" in rendered
    assert "frago云端运维 [机器人] (open_id: ou_bot_ops)" in rendered

    # Per-message speakers and hard @ rules are preserved separately
    assert "[当前说话人] 蔡佳 (open_id: ou_user_a)" in rendered
    assert '<at user_id="ou_user_a">蔡佳</at>' in rendered
    assert "[当前说话人] 未获取姓名 (open_id: ou_user_b)" in rendered
    assert '<at user_id="ou_user_b">对方</at>' in rendered
    assert rendered.count("[群聊回复硬规则]") == 2


def test_rendering_p2p_does_not_inject_group_roster_or_at_rule():
    svc = SimpleNamespace(_schedule_msg_map={})
    msgs = [
        {
            "type": "user_message",
            "channel": "feishu:cli_test",
            "channel_message_id": "om_p2p",
            "received_at": "2027-01-02 11:30:00",
            "prompt": "你好",
            "reply_context": {
                "chat_id": "oc_p2p1",
                "chat_name": "私聊:蔡佳",
                "chat_type": "p2p",
                "open_id": "ou_user_a",
                "sender_id": "ou_user_a",
                "sender_name": "蔡佳",
            },
        }
    ]
    rendered = format_queue_messages(svc, msgs)
    assert "[本群成员]" not in rendered
    assert "[群聊回复硬规则]" not in rendered
    assert "[本会话信息] 私聊:" in rendered


def test_rendering_group_truncation_over_50_members():
    svc = SimpleNamespace(_schedule_msg_map={})
    many_members = [
        {"open_id": f"ou_member_{i:03d}", "name": f"成员{i}", "role": "member"}
        for i in range(65)
    ]
    msgs = [
        {
            "type": "user_message",
            "channel": "feishu:cli_test",
            "channel_message_id": "om_big",
            "received_at": "2027-01-02 11:30:00",
            "prompt": "大群测试",
            "reply_context": {
                "chat_id": "oc_big",
                "chat_name": "大群",
                "chat_type": "group",
                "sender_id": "ou_member_000",
                "sender_name": "成员0",
                "chat_members": many_members,
                "chat_member_total": 120,
            },
        }
    ]
    rendered = format_queue_messages(svc, msgs)
    assert "展示前 50 位，共 120 人" in rendered
    assert "ou_member_049" in rendered
    assert "ou_member_050" not in rendered


# ── 4. feishu_pool paginated chat_members, miss refresh, bots & anti-loop ────


class _FakeMember:
    def __init__(self, member_id: str, name: str):
        self.member_id = member_id
        self.name = name


class _FakeMembersResp:
    def __init__(self, items: list[_FakeMember], *, has_more: bool = False, page_token: str = "", total: int = 0):
        self._ok = True
        self.data = SimpleNamespace(
            items=items,
            has_more=has_more,
            page_token=page_token,
            member_total=total or len(items),
        )

    def success(self) -> bool:
        return self._ok


def test_feishu_pool_paginated_members_bot_discovery_and_new_member_refresh():
    delivered: list[dict[str, Any]] = []

    async def on_msg(_ch, payload):
        delivered.append(payload)
        return True

    ch = ChannelConfig(
        name="feishu:cli_test",
        poll_recipe="feishu_stream_messages",
        notify_recipe="feishu_send_message",
        secret_profile="cli_test",
    )
    conn = FeishuChannelConnection(
        ch,
        on_message=on_msg,
        enable_directory_write=False,
        enable_reaction=False,
    )
    conn._bot_open_id = "ou_bot_self"
    conn._bot_name = "frago开发"

    call_count = {"members": 0}
    extra_joined = {"active": False}

    def fake_members_get(req):
        call_count["members"] += 1
        token = getattr(req, "page_token", "") or ""
        if not token:
            items = [_FakeMember("ou_user_1", "蔡佳"), _FakeMember("ou_user_2", "李四")]
            if extra_joined["active"]:
                items.append(_FakeMember("ou_new_joiner", "新人小赵"))
            return _FakeMembersResp(items, has_more=True, page_token="p2", total=102)
        return _FakeMembersResp([_FakeMember("ou_user_101", "百人后成员")], has_more=False, total=102)

    fake_api = SimpleNamespace(
        im=SimpleNamespace(
            v1=SimpleNamespace(
                chat=SimpleNamespace(
                    get=lambda _req: SimpleNamespace(
                        success=lambda: True, data=SimpleNamespace(name="研发群")
                    )
                ),
                chat_members=SimpleNamespace(get=fake_members_get),
            )
        ),
        contact=SimpleNamespace(
            v3=SimpleNamespace(
                user=SimpleNamespace(
                    get=lambda _req: SimpleNamespace(success=lambda: False, data=None)
                )
            )
        ),
    )
    conn._api = fake_api

    # 1) Paginated fetch finds member on page 2
    name_p2 = conn._resolve_user_name_sync("ou_user_101", chat_id="oc_g1")
    assert name_p2 == "百人后成员"
    assert call_count["members"] == 2

    # 2) New member joins inside 600s cache window -> debounced forced refresh resolves them
    extra_joined["active"] = True
    conn._chat_members_refresh_at["oc_g1"] = 0.0  # past 15s debounce window
    assert conn._resolve_user_name_sync("ou_new_joiner", chat_id="oc_g1") == "新人小赵"

    # 3) Full event handling: human mentions self + peer bot -> reply_context has sender_name + roster with bots
    ev = SimpleNamespace(
        header=SimpleNamespace(event_id="ev_1"),
        event=SimpleNamespace(
            sender=SimpleNamespace(
                sender_id=SimpleNamespace(open_id="ou_user_1"),
                sender_type="user",
            ),
            message=SimpleNamespace(
                message_id="om_100",
                chat_id="oc_g1",
                chat_type="group",
                create_time="1798860000000",
                message_type="text",
                content='{"text":"@_user_1 @_user_2 同步一下"}',
                parent_id=None,
                root_id="",
                thread_id="",
                mentions=[
                    SimpleNamespace(
                        key="@_user_1",
                        id=SimpleNamespace(open_id="ou_bot_self", union_id="", user_id=""),
                        name="frago开发",
                    ),
                    SimpleNamespace(
                        key="@_user_2",
                        id=SimpleNamespace(open_id="ou_bot_ops", union_id="", user_id=""),
                        name="frago云端运维",
                    ),
                ],
            ),
        ),
    )
    asyncio.run(conn._handle_message_event(ev))
    assert len(delivered) == 1
    rc = delivered[0]["reply_context"]
    assert rc["sender_name"] == "蔡佳"
    assert rc["sender_type"] == "user"
    by_id = {m["open_id"]: m for m in rc["chat_members"]}
    assert by_id["ou_user_1"]["name"] == "蔡佳"
    assert by_id["ou_bot_ops"] == {"open_id": "ou_bot_ops", "name": "frago云端运维", "role": "bot"}
    assert by_id["ou_bot_self"] == {"open_id": "ou_bot_self", "name": "frago开发", "role": "bot"}

    # 4) Anti-loop guard preserved: sender_type == "app" MUST still be ignored
    app_ev = SimpleNamespace(
        header=SimpleNamespace(event_id="ev_2"),
        event=SimpleNamespace(
            sender=SimpleNamespace(
                sender_id=SimpleNamespace(open_id="ou_bot_ops"),
                sender_type="app",
            ),
            message=ev.event.message,
        ),
    )
    asyncio.run(conn._handle_message_event(app_ev))
    assert len(delivered) == 1


# ── 5. Bundled recipes parity ────────────────────────────────────────────────


def test_bundled_feishu_send_message_at_compilation():
    mod = _load_bundled_recipe_module("feishu_send_message", "bundled_feishu_send_message_test")
    sample = '<at user_id="ou_50163e43de5639cce221ece1d5fc9397">蔡佳</at> 测试'
    assert mod.compile_feishu_at_tags(sample, "card_v2") == "<at id=ou_50163e43de5639cce221ece1d5fc9397></at> 测试"
    assert mod.compile_feishu_at_tags(sample, "rich_post") == "<at id=ou_50163e43de5639cce221ece1d5fc9397></at> 测试"
    assert mod.compile_feishu_at_tags(sample, "plain_text") == sample
    assert mod.is_lightweight_plain_text(sample) is True


def test_bundled_feishu_stream_messages_v240_converged_capabilities():
    mod = _load_bundled_recipe_module("feishu_stream_messages", "bundled_feishu_stream_messages_test")
    cls = mod.FeishuStreamMessages
    assert cls.version == "2.4.0"
    assert hasattr(cls, "mode_download_resources")
    assert hasattr(cls, "_expand_merge_forward")
    assert hasattr(cls, "_resolve_user_name")
    assert hasattr(cls, "_fetch_chat_members_rest")
    assert hasattr(cls, "_collect_group_roster")
    assert hasattr(mod, "_SilentUnsubscribedEventDispatcher")
