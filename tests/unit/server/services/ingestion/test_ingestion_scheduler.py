"""Unit tests for IngestionScheduler multi-instance profile propagation (#153) and multi-bot isolation (#175)."""

from __future__ import annotations

import asyncio
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from frago.server.services.ingestion.scheduler import ChannelConfig, IngestionScheduler


def _load_feishu_stream_module():
    """Load bundled feishu_stream_messages recipe with standalone runtime on sys.path."""
    import sys

    runtime_dir = str(
        Path(__file__).resolve().parents[5] / "src/frago/recipes/runtime"
    )
    recipe_path = (
        Path(__file__).resolve().parents[5]
        / "src/frago/resources/recipes/atomic/system/feishu_stream_messages/recipe.py"
    )
    added = runtime_dir not in sys.path
    if added:
        sys.path.insert(0, runtime_dir)
    prev_dont_write = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        import frago_recipe

        spec = importlib.util.spec_from_file_location("feishu_stream_test_mod", recipe_path)
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        with patch.object(frago_recipe.Recipe, "main", classmethod(lambda cls, argv=None: None)):
            spec.loader.exec_module(mod)
        return mod
    finally:
        sys.dont_write_bytecode = prev_dont_write
        if added and runtime_dir in sys.path:
            sys.path.remove(runtime_dir)


class TestIngestionSchedulerSecretProfile:
    @pytest.mark.asyncio
    async def test_stream_loop_propagates_secret_profile_into_params_for_multi_instance(self):
        default_ch = ChannelConfig(
            name="feishu",
            poll_recipe="feishu_stream_messages",
            notify_recipe="feishu_send_message",
            mode="stream",
            secret_profile=None,
        )
        bot_b_ch = ChannelConfig(
            name="feishu:bot_b",
            poll_recipe="feishu_stream_messages",
            notify_recipe="feishu_send_message",
            mode="stream",
            secret_profile="  bot_b  ",
        )
        scheduler = IngestionScheduler([default_ch, bot_b_ch])
        captured_specs = []

        class _FakeSupervisor:
            def __init__(self, spec, sink, *, runner=None, stop_event=None):
                captured_specs.append(spec)

            async def run(self):
                return None

        with patch(
            "frago.server.services.recipe_supervisor.RecipeSupervisor",
            _FakeSupervisor,
        ):
            await scheduler._stream_loop(default_ch)
            await scheduler._stream_loop(bot_b_ch)

        assert len(captured_specs) == 2

        default_spec, bot_b_spec = captured_specs
        assert default_spec.params == {"notify_recipe": "feishu_send_message"}
        assert default_spec.secret_profile is None

        assert bot_b_spec.params == {
            "notify_recipe": "feishu_send_message",
            "secret_profile": "bot_b",
        }
        assert bot_b_spec.secret_profile == "bot_b"

    @pytest.mark.asyncio
    async def test_poll_channel_propagates_secret_profile_into_params(self):
        default_ch = ChannelConfig(
            name="mail_default",
            poll_recipe="mail_poll",
            notify_recipe="mail_send",
            mode="poll",
            secret_profile="   ",
        )
        work_ch = ChannelConfig(
            name="mail_work",
            poll_recipe="mail_poll",
            notify_recipe="mail_send",
            mode="poll",
            secret_profile=" work_bot ",
        )
        scheduler = IngestionScheduler([default_ch, work_ch])
        fake_runner = MagicMock()
        fake_runner.run.return_value = {"success": True, "data": {"messages": []}}
        scheduler._runner = fake_runner

        await scheduler._poll_channel(default_ch)
        await scheduler._poll_channel(work_ch)

        assert fake_runner.run.call_count == 2
        first_args, first_kwargs = fake_runner.run.call_args_list[0]
        assert first_args == ("mail_poll",)
        assert first_kwargs == {
            "params": {"notify_recipe": "mail_send"},
            "secret_profile": None,
        }

        second_args, second_kwargs = fake_runner.run.call_args_list[1]
        assert second_args == ("mail_poll",)
        assert second_kwargs == {
            "params": {"notify_recipe": "mail_send", "secret_profile": "work_bot"},
            "secret_profile": "work_bot",
        }

    @pytest.mark.asyncio
    async def test_stream_specs_isolate_feishu_directory_filenames(self):
        """Two stream channel instances with different profiles resolve distinct directory files."""
        ch_a = ChannelConfig(
            name="feishu",
            poll_recipe="feishu_stream_messages",
            notify_recipe="feishu_send_message",
            mode="stream",
            secret_profile=None,
        )
        ch_b = ChannelConfig(
            name="feishu:bot_b",
            poll_recipe="feishu_stream_messages",
            notify_recipe="feishu_send_message",
            mode="stream",
            secret_profile="bot_b",
        )
        params_a, _ = IngestionScheduler._channel_recipe_params(ch_a)
        params_b, _ = IngestionScheduler._channel_recipe_params(ch_b)

        mod = _load_feishu_stream_module()
        recipe_cls = mod.FeishuStreamMessages
        inst_a = recipe_cls(params_a)
        inst_b = recipe_cls(params_b)

        fname_a = inst_a._directory_filename()
        fname_b = inst_b._directory_filename()
        assert fname_a == "directory.json"
        assert fname_b == "directory.bot_b.json"
        assert fname_a != fname_b


def _make_mention(
    key: str | None,
    *,
    open_id: str | None = None,
    user_id: str | None = None,
    union_id: str | None = None,
    name: str | None = None,
    empty_id: bool = False,
) -> SimpleNamespace:
    mid = None if empty_id else SimpleNamespace(open_id=open_id, user_id=user_id, union_id=union_id)
    return SimpleNamespace(key=key, id=mid, name=name)


def _make_feishu_event(
    *,
    msg_id: str,
    chat_id: str,
    text: str,
    chat_type: str = "group",
    sender_id: str = "ou_sender_1",
    sender_type: str = "user",
    mentions: list | None = None,
    parent_id: str | None = None,
    msg_type: str = "text",
) -> SimpleNamespace:
    message = SimpleNamespace(
        message_id=msg_id,
        chat_id=chat_id,
        chat_type=chat_type,
        create_time="1765890000000",
        message_type=msg_type,
        content=json.dumps({"text": text}, ensure_ascii=False),
        mentions=mentions or [],
        parent_id=parent_id,
    )
    sender = SimpleNamespace(
        sender_id=SimpleNamespace(open_id=sender_id),
        sender_type=sender_type,
    )
    return SimpleNamespace(event=SimpleNamespace(message=message, sender=sender))


def _make_stream_bot(
    mod,
    bot_open_id: str,
    *,
    secret_profile: str | None = None,
    p2p_policy: dict | None = None,
    chat_bindings: dict | None = None,
    extra_params: dict | None = None,
    quoted_map: dict[str, str] | None = None,
):
    params = dict(extra_params or {})
    if secret_profile:
        params["secret_profile"] = secret_profile
    bot = mod.FeishuStreamMessages(params)
    bot._bot_open_id = bot_open_id
    if p2p_policy is not None:
        bot._p2p_policy = dict(p2p_policy)
    if chat_bindings is not None:
        bot._chat_bindings = dict(chat_bindings)

    sent: list[dict] = []
    reacted: list[str] = []
    logs: list[str] = []

    bot._send = lambda payload: sent.append(payload)
    bot._react = lambda message_id, emoji_type="OK": reacted.append(message_id)
    bot._record = MagicMock()
    bot._chat_name = lambda cid: f"群:{cid}"
    bot.log = lambda msg: logs.append(str(msg))
    if quoted_map is not None:
        bot._quoted_text = lambda pid: quoted_map.get(pid)
    else:
        bot._quoted_text = lambda pid: None
    return bot, sent, reacted, logs


class TestFeishuMultiBotGateAndSchedulerDedup:
    """PM-RELEASE-20261217-FEISHU-MULTIBOT-175-1 验收矩阵 T-01 至 T-12。"""

    def test_t01_multi_bot_group_at_primary_with_frago_blocks_secondary(self):
        """T-01: 双机器人同群 · @主 含 frago，主放行打表情，副拦截不投递不打表情。"""
        mod = _load_feishu_stream_module()
        bot_a, sent_a, reacted_a, _ = _make_stream_bot(mod, "ou_bot_a")
        bot_b, sent_b, reacted_b, logs_b = _make_stream_bot(
            mod, "ou_bot_b", secret_profile="bot_b"
        )
        ev = _make_feishu_event(
            msg_id="om_t01",
            chat_id="oc_group_1",
            text="@_user_1 请查一下 frago 日志",
            mentions=[_make_mention("@_user_1", open_id="ou_bot_a", name="主助理")],
        )

        bot_a._handle(ev)
        bot_b._handle(ev)

        assert len(sent_a) == 1
        assert sent_a[0]["id"] == "om_t01"
        assert sent_a[0]["prompt"] == "请查一下 frago 日志"
        assert reacted_a == ["om_t01"]

        assert sent_b == []
        assert reacted_b == []
        assert any("显式 @ 非本机器人" in line for line in logs_b)

    def test_t02_multi_bot_group_at_secondary_with_frago_blocks_primary(self):
        """T-02: 双机器人同群 · @副 含 frago，副放行打表情，主拦截不投递不打表情。"""
        mod = _load_feishu_stream_module()
        bot_a, sent_a, reacted_a, logs_a = _make_stream_bot(mod, "ou_bot_a")
        bot_b, sent_b, reacted_b, _ = _make_stream_bot(
            mod, "ou_bot_b", secret_profile="bot_b"
        )
        ev = _make_feishu_event(
            msg_id="om_t02",
            chat_id="oc_group_1",
            text="@_user_1 请查一下 frago 日志",
            mentions=[_make_mention("@_user_1", open_id="ou_bot_b", name="副助理")],
        )

        bot_a._handle(ev)
        bot_b._handle(ev)

        assert sent_a == []
        assert reacted_a == []
        assert any("显式 @ 非本机器人" in line for line in logs_a)

        assert len(sent_b) == 1
        assert sent_b[0]["id"] == "om_t02"
        assert sent_b[0]["reply_context"]["secret_profile"] == "bot_b"
        assert reacted_b == ["om_t02"]

    @pytest.mark.asyncio
    async def test_t03_multi_bot_group_at_both_delivers_and_enqueues_distinct_conv_keys(self):
        """T-03: 双机器人同群 · 同消息 @主 @副，双方放行且调度器均入队并生成独立 conv_key。"""
        mod = _load_feishu_stream_module()
        bot_a, sent_a, reacted_a, _ = _make_stream_bot(mod, "ou_bot_a")
        bot_b, sent_b, reacted_b, _ = _make_stream_bot(
            mod, "ou_bot_b", secret_profile="bot_b"
        )
        ev = _make_feishu_event(
            msg_id="om_t03",
            chat_id="oc_group_shared",
            text="@_user_1 @_user_2 请协同核查 frago 异常",
            mentions=[
                _make_mention("@_user_1", open_id="ou_bot_a", name="主助理"),
                _make_mention("@_user_2", open_id="ou_bot_b", name="副助理"),
            ],
        )

        bot_a._handle(ev)
        bot_b._handle(ev)

        assert len(sent_a) == 1 and reacted_a == ["om_t03"]
        assert len(sent_b) == 1 and reacted_b == ["om_t03"]

        ch_a = ChannelConfig(
            name="feishu",
            poll_recipe="feishu_stream_messages",
            notify_recipe="feishu_send_message",
            mode="stream",
        )
        ch_b = ChannelConfig(
            name="feishu:bot_b",
            poll_recipe="feishu_stream_messages",
            notify_recipe="feishu_send_message",
            mode="stream",
            secret_profile="bot_b",
        )
        scheduler = IngestionScheduler([ch_a, ch_b])
        enqueued: list[dict] = []
        scheduler.set_pa_enqueue(AsyncMock(side_effect=lambda item: enqueued.append(item)))

        with patch("frago.decision_inbox.get_decision_inbox_service") as mock_inbox:
            mock_inbox.return_value.supersede_pending_for_conv.return_value = []
            ok_a = await scheduler.ingest_message(ch_a, sent_a[0])
            ok_b = await scheduler.ingest_message(ch_b, sent_b[0])

        assert ok_a is True
        assert ok_b is True
        assert len(enqueued) == 2
        assert enqueued[0]["channel"] == "feishu"
        assert enqueued[0]["conv_key"] == "feishu:oc_group_shared"
        assert enqueued[1]["channel"] == "feishu:bot_b"
        assert enqueued[1]["conv_key"] == "feishu:bot_b:oc_group_shared"
        assert enqueued[1]["reply_context"]["secret_profile"] == "bot_b"

    @pytest.mark.parametrize(
        ("text", "mention"),
        [
            (
                "@_user_1 你看下 frago 文档",
                _make_mention("@_user_1", open_id="ou_human_colleague", name="张三"),
            ),
            (
                "@_user_1 请转给 @frago 处理",
                _make_mention("@_user_1", open_id="ou_human_colleague", name="张三"),
            ),
            (
                "@_user_1 看一下 FRAGO 进度",
                _make_mention("@_user_1", user_id="u_human_only", name="李四"),
            ),
            (
                "@_user_1 看一下 frago 进度",
                _make_mention("@_user_1", union_id="on_human_only", name="王五"),
            ),
        ],
    )
    def test_t04_group_at_human_colleague_with_frago_blocked(self, text, mention):
        """T-04: 群聊 · @人类同事 含 frago 或纯文本 @frago，未被 @ 机器人严格拦截不打表情。"""
        mod = _load_feishu_stream_module()
        bot, sent, reacted, logs = _make_stream_bot(mod, "ou_bot_a")
        ev = _make_feishu_event(
            msg_id="om_t04",
            chat_id="oc_group_1",
            text=text,
            mentions=[mention],
        )

        bot._handle(ev)

        assert sent == []
        assert reacted == []
        assert any("显式 @ 非本机器人" in line for line in logs)

    @pytest.mark.parametrize(
        "mention",
        [
            _make_mention("@_all", empty_id=True, name="所有人"),
            _make_mention("@_all", open_id="all", name="所有人"),
            _make_mention("@_user_1", open_id="all", name="所有人"),
        ],
    )
    def test_t05_group_at_all_with_frago_blocked(self, mention):
        """T-05: 群聊 · @所有人 含 frago，未被单独 @ 的机器人严格拦截不打表情。"""
        mod = _load_feishu_stream_module()
        bot, sent, reacted, logs = _make_stream_bot(mod, "ou_bot_a")
        ev = _make_feishu_event(
            msg_id="om_t05",
            chat_id="oc_group_1",
            text="@_all 今晚 frago 维护通知",
            mentions=[mention],
        )

        bot._handle(ev)

        assert sent == []
        assert reacted == []
        assert any("显式 @ 非本机器人" in line for line in logs)

    def test_t06_group_at_all_and_bot_a_allows_bot_a_blocks_bot_b(self):
        """T-06: 群聊 · @所有人 且同时 @本机器人，命中 P1 的机器人 A 放行，机器人 B 拦截。"""
        mod = _load_feishu_stream_module()
        bot_a, sent_a, reacted_a, _ = _make_stream_bot(mod, "ou_bot_a")
        bot_b, sent_b, reacted_b, logs_b = _make_stream_bot(
            mod, "ou_bot_b", secret_profile="bot_b"
        )
        ev = _make_feishu_event(
            msg_id="om_t06",
            chat_id="oc_group_1",
            text="@_all @_user_1 请跟进 frago 发布",
            mentions=[
                _make_mention("@_all", empty_id=True, name="所有人"),
                _make_mention("@_user_1", open_id="ou_bot_a", name="主助理"),
            ],
        )

        bot_a._handle(ev)
        bot_b._handle(ev)

        assert len(sent_a) == 1
        assert reacted_a == ["om_t06"]
        assert sent_b == []
        assert reacted_b == []
        assert any("显式 @ 非本机器人" in line for line in logs_b)

    def test_t07_group_no_mention_or_empty_placeholder_with_frago_allowed(self):
        """T-07: 群聊 · 无有效显式 @ 且含 frago/@frago 命中 P3 放行；空占位不误伤 P3。"""
        mod = _load_feishu_stream_module()
        bot, sent, reacted, _ = _make_stream_bot(mod, "ou_bot_a")

        ev_kw = _make_feishu_event(
            msg_id="om_t07_kw",
            chat_id="oc_group_1",
            text="大家看下 FRAGO 今天状态",
            mentions=[],
        )
        ev_at_frago = _make_feishu_event(
            msg_id="om_t07_at",
            chat_id="oc_group_1",
            text="@frago 汇总一下",
            mentions=[],
        )
        ev_empty_placeholder = _make_feishu_event(
            msg_id="om_t07_empty_m",
            chat_id="oc_group_1",
            text="请 frago 看一下",
            mentions=[_make_mention("@_user_1", open_id="", user_id=None, union_id="  ")],
        )
        ev_irrelevant = _make_feishu_event(
            msg_id="om_t07_skip",
            chat_id="oc_group_1",
            text="中午吃什么",
            mentions=[],
        )

        bot._handle(ev_kw)
        bot._handle(ev_at_frago)
        bot._handle(ev_empty_placeholder)
        bot._handle(ev_irrelevant)

        assert [item["id"] for item in sent] == ["om_t07_kw", "om_t07_at", "om_t07_empty_m"]
        assert reacted == ["om_t07_kw", "om_t07_at", "om_t07_empty_m"]

    def test_t08_group_bare_mention_and_quoted_mention_no_regression(self):
        """T-08: 群聊 · 纯 @本机器人 与 引用+@本机器人 保持 bare_mention 与 quoted_message 零回归。"""
        mod = _load_feishu_stream_module()
        bot, sent, reacted, _ = _make_stream_bot(
            mod,
            "ou_bot_a",
            quoted_map={"om_parent_1": "上文被引用内容"},
        )

        ev_bare = _make_feishu_event(
            msg_id="om_t08_bare",
            chat_id="oc_group_1",
            text="@_user_1",
            mentions=[_make_mention("@_user_1", open_id="ou_bot_a", name="主助理")],
        )
        ev_quoted = _make_feishu_event(
            msg_id="om_t08_quote",
            chat_id="oc_group_1",
            text="@_user_1",
            mentions=[_make_mention("@_user_1", open_id="ou_bot_a", name="主助理")],
            parent_id="om_parent_1",
        )

        bot._handle(ev_bare)
        bot._handle(ev_quoted)

        assert len(sent) == 2
        assert sent[0]["reply_context"].get("bare_mention") is True
        assert "仅 @ 了你" in sent[0]["prompt"]
        assert "<quoted_message>上文被引用内容</quoted_message>" in sent[1]["prompt"]
        assert sent[1]["reply_context"].get("bare_mention") is True
        assert reacted == ["om_t08_bare", "om_t08_quote"]

    def test_t09_p2p_direct_pass_whitelist_and_require_keyword_no_regression(self):
        """T-09: 1v1 私聊（p2p）默认直放、白名单与 require_keyword 行为零回归。"""
        mod = _load_feishu_stream_module()

        # 1. 默认 p2p 无 @ 无 frago 直接放行
        bot_open, sent_open, reacted_open, _ = _make_stream_bot(mod, "ou_bot_a")
        ev_p2p = _make_feishu_event(
            msg_id="om_t09_1",
            chat_id="oc_p2p_1",
            chat_type="p2p",
            sender_id="ou_me",
            text="帮我看下今天的日程",
            mentions=[],
        )
        bot_open._handle(ev_p2p)
        assert len(sent_open) == 1
        assert sent_open[0]["reply_context"]["open_id"] == "ou_me"
        assert reacted_open == ["om_t09_1"]

        # 2. p2p 白名单模式
        bot_wl, sent_wl, reacted_wl, _ = _make_stream_bot(
            mod,
            "ou_bot_a",
            p2p_policy={
                "enabled": True,
                "require_keyword": False,
                "whitelist_mode": "whitelist_only",
                "whitelist_open_ids": ["ou_allowed"],
            },
        )
        bot_wl._handle(
            _make_feishu_event(
                msg_id="om_t09_denied",
                chat_id="oc_p2p_2",
                chat_type="p2p",
                sender_id="ou_stranger",
                text="你好",
            )
        )
        bot_wl._handle(
            _make_feishu_event(
                msg_id="om_t09_ok",
                chat_id="oc_p2p_3",
                chat_type="p2p",
                sender_id="ou_allowed",
                text="你好",
            )
        )
        assert [x["id"] for x in sent_wl] == ["om_t09_ok"]
        assert reacted_wl == ["om_t09_ok"]

        # 3. p2p 显式开启 require_keyword
        bot_kw, sent_kw, reacted_kw, _ = _make_stream_bot(
            mod,
            "ou_bot_a",
            extra_params={"p2p_require_keyword": True},
        )
        bot_kw._handle(
            _make_feishu_event(
                msg_id="om_t09_nokw",
                chat_id="oc_p2p_4",
                chat_type="p2p",
                sender_id="ou_me",
                text="普通私聊消息",
            )
        )
        bot_kw._handle(
            _make_feishu_event(
                msg_id="om_t09_haskw",
                chat_id="oc_p2p_4",
                chat_type="p2p",
                sender_id="ou_me",
                text="frago 普通私聊消息",
            )
        )
        assert [x["id"] for x in sent_kw] == ["om_t09_haskw"]
        assert reacted_kw == ["om_t09_haskw"]

    @pytest.mark.asyncio
    async def test_t10_scheduler_cross_channel_dedup_isolation(self):
        """T-10: 调度器跨通道去重隔离，同一 msg_id 在不同通道均入队，互不吞噬。"""
        ch_a = ChannelConfig(
            name="feishu",
            poll_recipe="feishu_stream_messages",
            notify_recipe="feishu_send_message",
            mode="stream",
        )
        ch_b = ChannelConfig(
            name="feishu:bot_b",
            poll_recipe="feishu_stream_messages",
            notify_recipe="feishu_send_message",
            mode="stream",
            secret_profile="bot_b",
        )
        scheduler = IngestionScheduler([ch_a, ch_b])
        pa_enqueue = AsyncMock()
        scheduler.set_pa_enqueue(pa_enqueue)
        msg = {
            "id": "om_1",
            "prompt": "hello",
            "reply_context": {"chat_id": "oc_grp_1", "sender_id": "ou_u1"},
        }

        with patch("frago.decision_inbox.get_decision_inbox_service") as mock_inbox:
            mock_inbox.return_value.supersede_pending_for_conv.return_value = []
            first = await scheduler.ingest_message(ch_a, msg)
            second = await scheduler.ingest_message(ch_b, msg)

        assert first is True
        assert second is True
        assert pa_enqueue.await_count == 2
        assert pa_enqueue.await_args_list[0].args[0]["channel"] == "feishu"
        assert pa_enqueue.await_args_list[1].args[0]["channel"] == "feishu:bot_b"

    @pytest.mark.asyncio
    async def test_t11_scheduler_single_channel_idempotent_dedup(self):
        """T-11: 调度器单通道幂等防重，连续两次收到同一 msg_id 第二次跳过且不二次入队。"""
        ch_a = ChannelConfig(
            name="feishu",
            poll_recipe="feishu_stream_messages",
            notify_recipe="feishu_send_message",
            mode="stream",
        )
        scheduler = IngestionScheduler([ch_a])
        pa_enqueue = AsyncMock()
        scheduler.set_pa_enqueue(pa_enqueue)
        msg = {
            "id": "om_1",
            "prompt": "hello",
            "reply_context": {"chat_id": "oc_grp_1", "sender_id": "ou_u1"},
        }

        with patch("frago.decision_inbox.get_decision_inbox_service") as mock_inbox:
            mock_inbox.return_value.supersede_pending_for_conv.return_value = []
            first = await scheduler.ingest_message(ch_a, msg)
            second = await scheduler.ingest_message(ch_a, msg)

        assert first is True
        assert second is False
        assert pa_enqueue.await_count == 1
        # 飞书渠道本体声明 decision_card_auto_supersede_on_new_message=False，新发言绝不自动作废旧卡
        assert mock_inbox.return_value.supersede_pending_for_conv.call_count == 0

    @pytest.mark.asyncio
    async def test_t12_scheduler_per_channel_cap_isolation_and_reload_bucket_prune(self):
        """T-12: 通道独立容量窗口防挤出，以及 reload() 移除通道后清理残留去重桶。"""

        class _NoopStreamScheduler(IngestionScheduler):
            async def _stream_loop(self, ch: ChannelConfig) -> None:
                await self._stop_event.wait()

        ch_a = ChannelConfig(
            name="feishu",
            poll_recipe="feishu_stream_messages",
            notify_recipe="feishu_send_message",
            mode="stream",
        )
        ch_b = ChannelConfig(
            name="feishu:bot_b",
            poll_recipe="feishu_stream_messages",
            notify_recipe="feishu_send_message",
            mode="stream",
            secret_profile="bot_b",
        )
        scheduler = _NoopStreamScheduler([ch_a, ch_b])
        scheduler._seen_cap = 3
        pa_enqueue = AsyncMock()
        scheduler.set_pa_enqueue(pa_enqueue)

        def _msg(mid: str) -> dict:
            return {
                "id": mid,
                "prompt": f"msg {mid}",
                "reply_context": {"chat_id": "oc_grp_1", "sender_id": "ou_u1"},
            }

        with patch("frago.decision_inbox.get_decision_inbox_service") as mock_inbox:
            mock_inbox.return_value.supersede_pending_for_conv.return_value = []

            # 通道 B 先记录 om_b_keep
            assert await scheduler.ingest_message(ch_b, _msg("om_b_keep")) is True

            # 通道 A 灌入超过 _seen_cap(3) 的 8 条消息
            for idx in range(8):
                assert await scheduler.ingest_message(ch_a, _msg(f"om_a_{idx}")) is True

            # 通道 A 满载截断绝不挤出通道 B 的 om_b_keep
            assert await scheduler.ingest_message(ch_b, _msg("om_b_keep")) is False
            # 通道 A 内部 FIFO 生效：最新仍在桶内，最早已淘汰
            assert await scheduler.ingest_message(ch_a, _msg("om_a_7")) is False
            assert await scheduler.ingest_message(ch_a, _msg("om_a_0")) is True

        # reload 移除通道 B：清理通道 B 残留桶，保留仍在用通道 A 的桶
        await scheduler.reload(enabled=True, channels=[ch_a])
        await asyncio.sleep(0.01)
        assert "feishu:bot_b" not in scheduler._seen_msg_ids_by_channel
        assert "feishu" in scheduler._seen_msg_ids_by_channel

        # 整体停用后清理全部桶
        await scheduler.reload(enabled=False, channels=[ch_a])
        assert scheduler._seen_msg_ids_by_channel == {}
