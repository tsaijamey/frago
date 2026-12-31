"""WP-4 飞书配方家族回流与轻量加固离线单元测试（PM-RELEASE-20261224-CHANNEL-ROLLOVER-1）。"""

from __future__ import annotations

import ast
import json
import sys
import types
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

_ROOT = Path(__file__).resolve().parents[3]
_RUNTIME_DIR = _ROOT / "src" / "frago" / "recipes" / "runtime"
_OFFICIAL_FEISHU_DIR = (
    _ROOT / "src" / "frago" / "resources" / "recipes" / "atomic" / "system"
)


def _load_bundled_recipe(recipe_name: str, module_name: str):
    """在不污染 __pycache__、不触发 Recipe.main() 的前提下加载 Official 配方模块。"""
    runtime_str = str(_RUNTIME_DIR)
    added = False
    if runtime_str not in sys.path:
        sys.path.insert(0, runtime_str)
        added = True
    prev_dont_write = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    recipe_path = _OFFICIAL_FEISHU_DIR / recipe_name / "recipe.py"
    try:
        import frago_recipe

        mod = types.ModuleType(module_name)
        mod.__file__ = str(recipe_path)
        code = compile(recipe_path.read_text(encoding="utf-8"), str(recipe_path), "exec")
        with patch.object(
            frago_recipe.Recipe, "main", classmethod(lambda cls, argv=None: None)
        ):
            exec(code, mod.__dict__)  # noqa: S102
        return mod
    finally:
        sys.dont_write_bytecode = prev_dont_write
        if added and runtime_str in sys.path:
            sys.path.remove(runtime_str)


def _build_minimal_ogg_opus(samples_48k: int = 48000, pre_skip: int = 312) -> bytes:
    """构造可通过 RFC 3533/7845 校验的最小 Ogg Opus 字节流（零外部依赖）。"""

    def _ogg_page(granule: int, serial: int, seq: int, payload: bytes, header_type: int) -> bytes:
        segs = []
        rem = len(payload)
        while rem >= 255:
            segs.append(255)
            rem -= 255
        segs.append(rem)
        header = (
            b"OggS"
            + bytes([0, header_type])
            + granule.to_bytes(8, "little", signed=True)
            + serial.to_bytes(4, "little", signed=False)
            + seq.to_bytes(4, "little", signed=False)
            + (0).to_bytes(4, "little", signed=False)
            + bytes([len(segs)])
            + bytes(segs)
        )
        return header + payload

    opus_head = (
        b"OpusHead"
        + bytes([1, 1])  # version=1, channels=1
        + pre_skip.to_bytes(2, "little", signed=False)
        + (16000).to_bytes(4, "little", signed=False)
        + (0).to_bytes(2, "little", signed=False)
        + bytes([0])
    )
    page0 = _ogg_page(0, 12345, 0, opus_head, 0x02)
    page1 = _ogg_page(pre_skip + samples_48k, 12345, 1, b"\x00" * 16, 0x04)
    return page0 + page1


def _make_stream_instance(mod, params: dict[str, Any] | None = None):
    rec = mod.FeishuStreamMessages(params=params or {})
    rec._bot_open_id = "ou_bot_self"
    rec._p2p_policy = dict(mod.DEFAULT_P2P_POLICY)
    rec._chat_bindings = {}
    rec._chat_name = lambda cid: "协作测试群"
    rec._record = MagicMock()
    rec._react = MagicMock()
    rec._quoted_text = MagicMock(return_value=None)
    rec.log = lambda *a, **kw: None
    rec.warn = lambda *a, **kw: None
    sent: list[dict[str, Any]] = []
    rec._send = lambda payload: sent.append(payload)
    return rec, sent


def _make_msg_event(
    *,
    msg_id: str = "om_test_1",
    chat_id: str = "oc_group_1",
    chat_type: str = "group",
    msg_type: str = "text",
    content: dict[str, Any] | str | None = None,
    mentions: list[Any] | None = None,
    parent_id: str | None = None,
    root_id: str | None = None,
    thread_id: str | None = None,
    event_id: str | None = None,
    create_time: str = "1798000000000",
    sender_id: str = "ou_user_1",
    sender_type: str = "user",
):
    raw_content = json.dumps(content if content is not None else {"text": ""}) if not isinstance(content, str) else content
    msg = types.SimpleNamespace(
        message_id=msg_id,
        chat_id=chat_id,
        chat_type=chat_type,
        create_time=create_time,
        message_type=msg_type,
        content=raw_content,
        mentions=mentions or [],
        parent_id=parent_id,
        root_id=root_id,
        thread_id=thread_id,
    )
    sender = types.SimpleNamespace(
        sender_id=types.SimpleNamespace(open_id=sender_id),
        sender_type=sender_type,
    )
    header = types.SimpleNamespace(event_id=event_id) if event_id is not None else None
    ev = types.SimpleNamespace(message=msg, sender=sender)
    return types.SimpleNamespace(header=header, event=ev)


# ── B4: J3 关键词门禁前移至附件下载之前 ───────────────────────────────────────


def test_b4_keyword_gate_blocks_extract_before_attachment_download():
    mod = _load_bundled_recipe("feishu_stream_messages", "wp4_stream_b4")
    rec, sent = _make_stream_instance(mod)
    extract_mock = MagicMock(side_effect=AssertionError("must not download attachments when blocked"))
    rec._extract = extract_mock

    # 1. 群聊普通大文件未 @ 且无关键词 -> 严禁触发 _extract
    rec._handle(
        _make_msg_event(
            msg_id="om_file_skip",
            msg_type="file",
            content={"file_key": "fk_huge", "file_name": "chat.aac"},
        )
    )
    # 2. 群聊图片未 @ -> 严禁触发 _extract
    rec._handle(
        _make_msg_event(
            msg_id="om_img_skip",
            msg_type="image",
            content={"image_key": "img_huge"},
        )
    )
    # 3. 群聊图文 post 无 frago -> 严禁触发 _extract
    rec._handle(
        _make_msg_event(
            msg_id="om_post_skip",
            msg_type="post",
            content={
                "title": "日常分享",
                "zh_cn": [
                    [
                        {"tag": "text", "text": "午饭吃什么"},
                        {"tag": "img", "image_key": "img_lunch"},
                    ]
                ],
            },
        )
    )
    # 4. system 消息 -> 严禁触发 _extract
    rec._handle(_make_msg_event(msg_id="om_sys", msg_type="system", content={"text": "frago joined"}))

    extract_mock.assert_not_called()
    assert sent == []
    rec._react.assert_not_called()

    # 5. 群聊图文 post 正文含 frago -> 允许进入 _extract
    rec._extract = MagicMock(return_value=("请 frago 看图", "[图片: /tmp/x.png]", ["/tmp/x.png"]))
    rec._handle(
        _make_msg_event(
            msg_id="om_post_hit",
            msg_type="post",
            content={
                "title": "需求评审",
                "zh_cn": [
                    [
                        {"tag": "text", "text": "请 frago 看图"},
                        {"tag": "img", "image_key": "img_spec"},
                    ]
                ],
            },
        )
    )
    rec._extract.assert_called_once()
    assert len(sent) == 1
    assert sent[0]["reply_context"]["attachments"] == ["/tmp/x.png"]

    # 6. 群聊文件显式 @本机器人 -> 允许进入 _extract
    rec._extract = MagicMock(return_value=("", "[文件: /tmp/a.pdf]", ["/tmp/a.pdf"]))
    bot_mention = types.SimpleNamespace(
        key="@_user_1",
        id=types.SimpleNamespace(open_id="ou_bot_self", union_id=None, user_id=None),
        name="Frago",
    )
    rec._handle(
        _make_msg_event(
            msg_id="om_file_at",
            msg_type="file",
            content={"file_key": "fk_ok", "file_name": "a.pdf"},
            mentions=[bot_mention],
        )
    )
    rec._extract.assert_called_once()
    assert len(sent) == 2

    # 7. p2p 私聊默认豁免关键词 -> 允许进入 _extract
    rec._extract = MagicMock(return_value=("", "[文件: /tmp/p.pdf]", ["/tmp/p.pdf"]))
    rec._handle(
        _make_msg_event(
            msg_id="om_p2p_file",
            chat_id="oc_p2p_1",
            chat_type="p2p",
            msg_type="file",
            content={"file_key": "fk_p2p", "file_name": "p.pdf"},
        )
    )
    rec._extract.assert_called_once()
    assert len(sent) == 3


# ── B3: reply_context 补传 5 项只读原生字段 ───────────────────────────────────


def test_b3_reply_context_passthrough_native_readonly_fields():
    mod = _load_bundled_recipe("feishu_stream_messages", "wp4_stream_b3")
    rec, sent = _make_stream_instance(mod)

    rec._handle(
        _make_msg_event(
            msg_id="om_meta_1",
            chat_id="oc_group_1",
            msg_type="text",
            content={"text": "frago 查看进展"},
            create_time="1798001234567",
            event_id="evt_999",
            parent_id="om_parent_1",
            root_id="om_root_1",
            thread_id="omt_thread_1",
        )
    )
    # 缺失可选字段时仍输出 5 个键（空字符串），保证结构稳定
    rec._handle(
        _make_msg_event(
            msg_id="om_meta_2",
            chat_id="oc_group_1",
            msg_type="text",
            content={"text": "frago 再确认"},
            create_time="1798001235000",
        )
    )

    assert len(sent) == 2
    rc1 = sent[0]["reply_context"]
    assert rc1["create_time"] == "1798001234567"
    assert rc1["event_id"] == "evt_999"
    assert rc1["msg_type"] == "text"
    assert rc1["root_id"] == "om_root_1"
    assert rc1["thread_id"] == "omt_thread_1"
    assert rc1["parent_message_id"] == "om_parent_1"

    rc2 = sent[1]["reply_context"]
    assert rc2["create_time"] == "1798001235000"
    assert rc2["event_id"] == ""
    assert rc2["msg_type"] == "text"
    assert rc2["root_id"] == ""
    assert rc2["thread_id"] == ""

    for forbidden in ("session_id", "step_count", "turn_count", "handoff"):
        assert forbidden not in rc1
        assert forbidden not in sent[0]


# ── B7: build_card_action_event 保留 raw_value 并补 secret_profile/chat_type ──


def test_b7_build_card_action_event_preserves_raw_value_profile_and_chat_type(
    monkeypatch: pytest.MonkeyPatch,
):
    mod = _load_bundled_recipe("feishu_stream_messages", "wp4_stream_b7")
    raw_val = {
        "correlation_id": "dec_001",
        "key": "A",
        "text": "同意",
        "custom_flag": "keep_me",
        "nested": {"slot": 2},
    }
    ev = types.SimpleNamespace(
        event=types.SimpleNamespace(
            operator=types.SimpleNamespace(open_id="ou_op", user_id="u_op"),
            action=types.SimpleNamespace(value=raw_val, form_value={}),
            context=types.SimpleNamespace(
                open_message_id="om_card_1",
                open_chat_id="oc_p2p_9",
                chat_type="p2p",
            ),
        )
    )

    payload = mod.build_card_action_event(ev, secret_profile="ops_bot")
    assert payload["secret_profile"] == "ops_bot"
    assert payload["context"]["chat_type"] == "p2p"
    assert payload["submission"]["raw_value"]["custom_flag"] == "keep_me"
    assert payload["submission"]["raw_value"]["nested"] == {"slot": 2}
    # 修改返回 dict 的顶层键不应污染原始 raw_val
    payload["submission"]["raw_value"]["custom_flag"] = "mutated"
    assert raw_val["custom_flag"] == "keep_me"

    # 单参数向后兼容
    legacy_payload = mod.build_card_action_event(ev)
    assert legacy_payload["secret_profile"] == ""
    assert legacy_payload["context"]["chat_type"] == "p2p"

    # _handle_card_action 自动透传实例 secret_profile
    captured: list[dict[str, Any]] = []
    fake_bus = types.SimpleNamespace(
        _call=lambda path, body, timeout=2.3: (
            captured.append({"path": path, "body": body, "timeout": timeout})
            or {"ok": True, "status": "answered", "toast": {"type": "success", "content": "ok"}}
        )
    )
    monkeypatch.setattr(mod.FeishuStreamMessages, "bus", property(lambda _self: fake_bus))
    rec = mod.FeishuStreamMessages(params={"secret_profile": "pm_bot"})
    rec._handle_card_action(ev)
    assert len(captured) == 1
    assert captured[0]["path"] == "/api/bus/card-action"
    assert captured[0]["body"]["secret_profile"] == "pm_bot"
    assert captured[0]["body"]["context"]["chat_type"] == "p2p"
    assert captured[0]["body"]["submission"]["raw_value"]["custom_flag"] == "keep_me"


# ── B11: mode_read_group_messages 单会话不硬编码 chat_type="group" ─────────────


@pytest.mark.parametrize(
    ("dir_chats", "extra_params", "expected_type"),
    [
        ([{"chat_id": "oc_dm_1", "name": "私聊:alice", "chat_type": "p2p"}], {}, "p2p"),
        ([], {}, "unknown"),
        ([], {"chat_type": "p2p"}, "p2p"),
        ([{"chat_id": "oc_grp_1", "name": "项目群", "chat_type": "group"}], {}, "group"),
    ],
)
def test_b11_read_group_messages_single_chat_type_not_hardcoded(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    dir_chats: list[dict[str, Any]],
    extra_params: dict[str, Any],
    expected_type: str,
):
    monkeypatch.setenv("FRAGO_RECIPE_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("FRAGO_SECRETS", json.dumps({"app_id": "cli_test", "app_secret": "sec_test"}))
    mod = _load_bundled_recipe("feishu_stream_messages", "wp4_stream_b11")

    target_id = dir_chats[0]["chat_id"] if dir_chats else "oc_unknown_1"
    rec = mod.FeishuStreamMessages(
        params={"mode": "read_group_messages", "chat_id": target_id, "save_snapshot": False, **extra_params}
    )
    rec.store.write_json({"app_id": "cli_test", "chats": dir_chats, "senders": []}, "directory.json")
    rec._fetch_tenant_token = lambda aid, sec: "tok"
    rec._fetch_chat_messages = lambda **kw: ([], False)

    res = rec.mode_read_group_messages()
    assert res["group_count"] == 1
    assert res["groups"][0]["chat_type"] == expected_type


# ── B5 & B6: _chat_name TTL 缓存 + _record 锁保护与 <slug> 备份命名 ────────────


def test_b5_chat_name_ttl_cache_and_no_error_caching(monkeypatch: pytest.MonkeyPatch):
    mod = _load_bundled_recipe("feishu_stream_messages", "wp4_stream_b5")
    clock = {"t": 100.0}
    monkeypatch.setattr(mod.time, "monotonic", lambda: clock["t"])

    calls = {"n": 0}
    should_fail = {"flag": False}

    def _fake_get(_req):
        calls["n"] += 1
        if should_fail["flag"]:
            return types.SimpleNamespace(success=lambda: False, data=None)
        return types.SimpleNamespace(
            success=lambda: True,
            data=types.SimpleNamespace(name=f"群名-{calls['n']}"),
        )

    fake_im_v1 = types.SimpleNamespace(
        GetChatRequest=types.SimpleNamespace(
            builder=lambda: types.SimpleNamespace(
                chat_id=lambda cid: types.SimpleNamespace(build=lambda: cid)
            )
        )
    )
    fake_lark = types.SimpleNamespace(api=types.SimpleNamespace(im=types.SimpleNamespace(v1=fake_im_v1)))
    monkeypatch.setitem(sys.modules, "lark_oapi", fake_lark)
    monkeypatch.setitem(sys.modules, "lark_oapi.api", fake_lark.api)
    monkeypatch.setitem(sys.modules, "lark_oapi.api.im", fake_lark.api.im)
    monkeypatch.setitem(sys.modules, "lark_oapi.api.im.v1", fake_im_v1)

    rec = mod.FeishuStreamMessages(params={})
    rec._api = types.SimpleNamespace(
        im=types.SimpleNamespace(v1=types.SimpleNamespace(chat=types.SimpleNamespace(get=_fake_get)))
    )

    assert rec._chat_name("oc_cache_1") == "群名-1"
    clock["t"] += 120.0
    assert rec._chat_name("oc_cache_1") == "群名-1"
    assert calls["n"] == 1

    # 越过 TTL (300s) 后重新拉取
    clock["t"] += 200.0
    assert rec._chat_name("oc_cache_1") == "群名-2"
    assert calls["n"] == 2

    # 失败不缓存，下次重试
    should_fail["flag"] = True
    assert rec._chat_name("oc_fail_1") == "oc_fail_1"
    should_fail["flag"] = False
    assert rec._chat_name("oc_fail_1") == "群名-4"
    assert calls["n"] == 4


def test_b6_record_uses_lock_and_slug_legacy_backup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("FRAGO_RECIPE_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("FRAGO_SECRETS", json.dumps({"app_id": "cli_new_app", "app_secret": "sec"}))
    mod = _load_bundled_recipe("feishu_stream_messages", "wp4_stream_b6")

    rec = mod.FeishuStreamMessages(params={"secret_profile": "ops-bot"})
    rec.store.write_json(
        {
            "app_id": "cli_old_app",
            "chats": [{"chat_id": "oc_old", "name": "旧群", "chat_type": "group"}],
            "senders": [],
        },
        "directory.ops-bot.json",
    )

    lock_events: list[str] = []
    orig_lock = rec.lock

    @contextmanager
    def _spy_lock(name: str = "run", stale_after: int = 600):
        lock_events.append(name)
        with orig_lock(name=name, stale_after=stale_after) as lf:
            yield lf

    rec.lock = _spy_lock
    rec._record("oc_new", "新群", "ou_1", "1798000000000", chat_type="group")

    assert lock_events == ["directory"]
    backups = sorted(p.name for p in tmp_path.glob("directory.legacy.*.json"))
    assert len(backups) == 1
    assert backups[0].startswith("directory.legacy.ops-bot.")

    # 当锁被占用时，_record 降级告警且不覆盖原名录
    lock_file = tmp_path / ".directory.lock"
    lock_file.write_text("99999", encoding="utf-8")
    try:
        rec2 = mod.FeishuStreamMessages(params={"secret_profile": "ops-bot"})
        rec2._record("oc_blocked", "不应写入", "ou_2", "1798000000001", chat_type="group")
        assert any("名录加锁失败" in w for w in rec2.warnings)
        saved = rec2.store.read_json("directory.ops-bot.json")
        cids = {c["chat_id"] for c in saved["chats"]}
        assert "oc_blocked" not in cids
        assert "oc_new" in cids
    finally:
        lock_file.unlink(missing_ok=True)


# ── B10 & B6: feishu_send_message v4.2.0 原生语音 + secret_profile 透传 ────────


def test_feishu_send_message_v4_2_audio_and_secret_profile_passthrough(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    mod = _load_bundled_recipe("feishu_send_message", "wp4_send_v42")
    assert mod.FeishuSendMessage.version == "4.2.0"

    # 1. 合法 Ogg Opus 直传：精确计算时长、上传 file_type="opus"、发送 msg_type="audio"
    opus_path = tmp_path / "voice.opus"
    opus_path.write_bytes(_build_minimal_ogg_opus(samples_48k=72000, pre_skip=312))
    is_valid, dur_ms, _ = mod.inspect_ogg_opus(opus_path)
    assert is_valid is True
    assert dur_ms == 1500

    upload_calls: list[dict[str, Any]] = []
    deliver_calls: list[dict[str, Any]] = []

    rec = mod.FeishuSendMessage(
        params={
            "chat_id": "oc_audio_group",
            "audio_path": str(opus_path),
            "reply_to_message_id": "om_ref_1",
        }
    )
    rec._client = lambda: object()
    rec._upload_file = lambda _c, path, ftype, *, duration_ms=None, file_name=None: (
        upload_calls.append({"path": path, "ftype": ftype, "duration_ms": duration_ms, "name": file_name})
        or "file_key_opus_001"
    )
    rec._deliver_message = lambda _c, rid, msg_type, content, *, receive_id_type="chat_id", reply_to_message_id="": (
        deliver_calls.append(
            {
                "rid": rid,
                "msg_type": msg_type,
                "content": content,
                "receive_id_type": receive_id_type,
                "reply_to": reply_to_message_id,
            }
        )
        or "om_audio_sent_1"
    )

    out = rec.mode_send()
    assert out["form"] == "audio"
    assert out["actual_render_format"] == "audio"
    assert out["file_key"] == "file_key_opus_001"
    assert out["file_type"] == "opus"
    assert out["audio_duration_ms"] == 1500
    assert out["audio_transcoded"] is False
    assert upload_calls[0]["ftype"] == "opus"
    assert upload_calls[0]["duration_ms"] == 1500
    assert deliver_calls[0]["msg_type"] == "audio"
    assert deliver_calls[0]["content"] == {"file_key": "file_key_opus_001"}
    assert deliver_calls[0]["reply_to"] == "om_ref_1"

    # 2. 非 Opus 文件且无 ffmpeg 时必须显式失败，严禁静默降级为 file
    from frago_recipe import RecipeFailed

    fake_mp3 = tmp_path / "bad.mp3"
    fake_mp3.write_bytes(b"NOT_AN_OGG_OPUS_FILE_" * 4)
    monkeypatch.setattr(mod, "_find_media_tool", lambda _name: None)
    rec_fail = mod.FeishuSendMessage(params={"chat_id": "oc_audio_group", "audio_path": str(fake_mp3)})
    rec_fail._client = lambda: object()
    rec_fail._deliver_message = MagicMock(side_effect=AssertionError("must not fall back to file"))
    with pytest.raises(RecipeFailed, match="绝不降级为 file 附件"):
        rec_fail.mode_send()

    # 3. _lookup_p2p_chat_id 透传 secret_profile 给 feishu_stream_messages:directory
    ask_calls: list[dict[str, Any]] = []
    rec_prof = mod.FeishuSendMessage(
        params={"open_id": "ou_alice", "reply_context": {"secret_profile": "sales_bot"}}
    )
    rec_prof.ask = lambda rname, mode, **kw: (
        ask_calls.append({"recipe": rname, "mode": mode, **kw})
        or {"chats": [{"chat_id": "oc_p2p_alice", "chat_type": "p2p", "open_id": "ou_alice"}]}
    )
    assert rec_prof._lookup_p2p_chat_id("ou_alice") == "oc_p2p_alice"
    assert ask_calls == [
        {
            "recipe": "feishu_stream_messages",
            "mode": "directory",
            "params": {"secret_profile": "sales_bot"},
            "timeout": 5,
        }
    ]


# ── B9: feishu_group_doc 写盘受 self.lock 保护且不丢并发条目 ───────────────────


def test_b9_group_doc_ledger_writes_use_self_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("FRAGO_RECIPE_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("FRAGO_SECRETS", json.dumps({"app_id": "cli_doc", "app_secret": "sec_doc"}))
    mod = _load_bundled_recipe("feishu_group_doc", "wp4_group_doc_b9")

    rec = mod.FeishuGroupDoc(
        params={"mode": "append", "chat_id": "oc_doc_1", "content": "# 第二章\n正文"}
    )
    initial_ledger = {
        "version": 1,
        "bindings": {
            "cli_doc::oc_doc_1": {
                "app_id": "cli_doc",
                "chat_id": "oc_doc_1",
                "doc_token": "doxcn_1",
                "doc_url": "https://feishu.cn/docx/doxcn_1",
                "title": "群档案",
                "pin_message_id": "om_pin_1",
                "pin_status": "pinned",
                "tab_status": "none",
                "recent_entries": [{"title": "第一章", "summary": "", "timestamp": "t0", "block_count": 1}],
            }
        },
    }
    rec.store.write_json(initial_ledger, "group_docs.json")
    rec._fetch_tenant_token = lambda aid, sec: "tok"

    # 模拟在网络写入期间另一进程先追加了「并发章」，校验 _mutate_ledger 锁内重读不丢更新
    def _insert_with_concurrent_write(_tok, _dtok, _blocks):
        cur = rec.store.read_json("group_docs.json")
        cur["bindings"]["cli_doc::oc_doc_1"]["recent_entries"].insert(
            0, {"title": "并发章", "summary": "", "timestamp": "t1", "block_count": 2}
        )
        rec.store.write_json(cur, "group_docs.json")

    rec._api_insert_blocks_at_top = _insert_with_concurrent_write
    rec._api_patch_card = lambda _tok, _mid, _card: None

    lock_names: list[str] = []
    orig_lock = rec.lock

    @contextmanager
    def _spy_lock(name: str = "run", stale_after: int = 600):
        lock_names.append(name)
        with orig_lock(name=name, stale_after=stale_after) as lf:
            yield lf

    rec.lock = _spy_lock
    res = rec.mode_append()
    assert lock_names == ["group_docs"]
    assert res["recent_count"] == 3
    saved = rec.store.read_json("group_docs.json")
    titles = [e["title"] for e in saved["bindings"]["cli_doc::oc_doc_1"]["recent_entries"]]
    assert titles == ["第二章", "并发章", "第一章"]

    # 锁占用时显式失败，不覆盖已有账本
    from frago_recipe import RecipeFailed

    lock_file = tmp_path / ".group_docs.lock"
    lock_file.write_text("99999", encoding="utf-8")
    try:
        rec_locked = mod.FeishuGroupDoc(
            params={"mode": "append", "chat_id": "oc_doc_1", "content": "# 第三章\n正文"}
        )
        rec_locked._fetch_tenant_token = lambda aid, sec: "tok"
        rec_locked._api_insert_blocks_at_top = lambda *_a: None
        rec_locked._api_patch_card = lambda *_a: None
        with pytest.raises(RecipeFailed, match="上一轮还在跑"):
            rec_locked.mode_append()
    finally:
        lock_file.unlink(missing_ok=True)


# ── AST 铁律复检：零会话状态 & feishu_send_message 零落盘 ────────────────────


def test_ast_zero_session_state_and_send_message_zero_disk_write():
    forbidden_keys = {
        "session_id",
        "step_count",
        "turn_count",
        "max_steps",
        "max_turns",
        "handoff",
        "rollover",
    }
    session_hits: list[str] = []
    send_write_hits: list[str] = []

    for recipe_dir in sorted(_OFFICIAL_FEISHU_DIR.glob("feishu_*")):
        py_path = recipe_dir / "recipe.py"
        if not py_path.is_file():
            continue
        tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=str(py_path))
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and node.name == "mode_reactions":
                session_hits.append(f"{recipe_dir.name}:{node.lineno}:mode_reactions")
            if isinstance(node, ast.Name) and node.id in forbidden_keys:
                session_hits.append(f"{recipe_dir.name}:{node.lineno}:Name({node.id})")
            elif isinstance(node, ast.Attribute) and node.attr in forbidden_keys:
                session_hits.append(f"{recipe_dir.name}:{node.lineno}:Attr({node.attr})")
            elif (
                isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and node.value in forbidden_keys
            ):
                session_hits.append(f"{recipe_dir.name}:{node.lineno}:Str({node.value})")

            if recipe_dir.name == "feishu_send_message":
                if isinstance(node, ast.Attribute) and node.attr in (
                    "store",
                    "data_dir",
                    "write_json",
                ):
                    send_write_hits.append(f"L{node.lineno}:.{node.attr}")
                if isinstance(node, ast.Attribute) and node.attr in ("write_text", "write_bytes"):
                    # 仅允许既有的 0700 TemporaryDirectory 内临时 Mermaid 渲染文件（jxa_path / html_path）
                    recv = node.value.id if isinstance(node.value, ast.Name) else ""
                    if recv not in ("jxa_path", "html_path"):
                        send_write_hits.append(f"L{node.lineno}:{recv}.{node.attr}")
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "open":
                    mode_val = "r"
                    if len(node.args) >= 2 and isinstance(node.args[1], ast.Constant):
                        mode_val = str(node.args[1].value)
                    for kw in node.keywords:
                        if kw.arg == "mode" and isinstance(kw.value, ast.Constant):
                            mode_val = str(kw.value.value)
                    if any(ch in mode_val for ch in ("w", "a", "x", "+")):
                        send_write_hits.append(f"L{node.lineno}:open({mode_val!r})")

    assert session_hits == []
    assert send_write_hits == []


# ── 飞书群卡指定决策人：Card 2.0 顶部渲染 & union_id 回调透传 ──────────────────


def test_decision_card_2_0_renders_assignee_banner_without_affecting_frozen_or_budget():
    mod = _load_bundled_recipe("feishu_send_message", "wp4_send_assignee")

    # 1. 有 allowed_operator_labels 时优先展示姓名列表，位于正文顶部
    card_labels = mod.build_decision_card_2_0(
        {
            "type": "single-choice",
            "correlation_id": "dec_assign_1",
            "question": "是否执行生产变更？",
            "options": [{"key": "A", "label": "执行", "effect": "立即变更"}],
            "allowed_operators": ["ou_wt", "ou_zs"],
            "allowed_operator_labels": ["汪婷", "张三"],
        },
        intro_text="前置背景说明",
    )
    elements = card_labels["body"]["elements"]
    assert elements[0] == {
        "tag": "markdown",
        "content": "**指定决策人**：汪婷、张三（仅限指定成员操作）",
    }
    assert elements[1]["content"] == "前置背景说明"

    # 2. 仅有 allowed_operators 时回落展示 ID 列表
    card_ids = mod.build_decision_card_2_0(
        {
            "type": "single-choice",
            "correlation_id": "dec_assign_2",
            "question": "是否继续？",
            "options": [{"key": "A", "label": "继续", "effect": "执行"}],
            "allowed_operators": ["ou_only_1"],
        }
    )
    assert card_ids["body"]["elements"][0] == {
        "tag": "markdown",
        "content": "**指定决策人**：ou_only_1（仅限指定成员操作）",
    }

    # 3. 未指定决策人时不插入提示元素
    card_open = mod.build_decision_card_2_0(
        {
            "type": "single-choice",
            "correlation_id": "dec_assign_3",
            "question": "普通卡片？",
            "options": [{"key": "A", "label": "好", "effect": "执行"}],
        }
    )
    assert "指定决策人" not in json.dumps(card_open, ensure_ascii=False)

    # 4. 超大 intro_text 仍遵守 MAX_CARD_JSON_BYTES 降级预算且保留顶部指定决策人提示
    card_huge = mod.build_decision_card_2_0(
        {
            "type": "single-choice",
            "correlation_id": "dec_assign_4",
            "question": "超长说明卡片？",
            "why": "长说明" * 4000,
            "options": [{"key": "A", "label": "确认", "effect": "继续"}],
            "allowed_operators": ["ou_wt"],
            "allowed_operator_labels": ["汪婷"],
        },
        intro_text="超长前言" * 5000,
    )
    assert len(json.dumps(card_huge, ensure_ascii=False).encode("utf-8")) <= mod.MAX_CARD_JSON_BYTES
    assert card_huge["body"]["elements"][0]["content"] == "**指定决策人**：汪婷（仅限指定成员操作）"

    # 5. 冻结态卡片不受影响
    frozen = mod.build_frozen_card_2_0(status="answered", summary_text="已选 A")
    assert frozen["header"]["template"] == "green"
    assert "指定决策人" not in json.dumps(frozen, ensure_ascii=False)


def test_build_card_action_event_includes_union_id_and_forbidden_does_not_freeze(
    monkeypatch: pytest.MonkeyPatch,
):
    mod = _load_bundled_recipe("feishu_stream_messages", "wp4_stream_union_id")
    ev = types.SimpleNamespace(
        event=types.SimpleNamespace(
            operator=types.SimpleNamespace(
                open_id="ou_op_1",
                user_id="u_op_1",
                union_id="on_union_999",
            ),
            action=types.SimpleNamespace(
                value={"correlation_id": "dec_lock_1", "key": "A"},
                form_value={},
            ),
            context=types.SimpleNamespace(
                open_message_id="om_card_9",
                open_chat_id="oc_group_9",
                chat_type="group",
            ),
        )
    )
    payload = mod.build_card_action_event(ev)
    assert payload["operator"] == {
        "open_id": "ou_op_1",
        "user_id": "u_op_1",
        "union_id": "on_union_999",
    }

    # 403 FORBIDDEN_OPERATOR 经 /api/bus/card-action 透传为 ok=False & status="pending" -> 仅弹 toast 不冻结卡片
    fake_bus = types.SimpleNamespace(
        _call=lambda _path, _body, timeout=2.3: {
            "ok": False,
            "error_code": "FORBIDDEN_OPERATOR",
            "status": "pending",
            "toast": {"type": "error", "content": "仅限指定决策人（汪婷）操作该决策卡"},
        }
    )
    monkeypatch.setattr(mod.FeishuStreamMessages, "bus", property(lambda _self: fake_bus))
    rec = mod.FeishuStreamMessages(params={})
    resp = rec._handle_card_action(ev)
    if isinstance(resp, dict):
        assert resp["toast"]["type"] == "error"
        assert resp["toast"]["content"] == "仅限指定决策人（汪婷）操作该决策卡"
        assert "card" not in resp
    else:
        assert resp.toast.type == "error"
        assert resp.toast.content == "仅限指定决策人（汪婷）操作该决策卡"
        assert getattr(resp, "card", None) is None


# ── 飞书群卡全员会签：Card 2.0 进度渲染 & 流式回调原地活卡刷新 ─────────────────


def test_decision_card_2_0_renders_countersign_progress_0_of_3_and_1_of_3():
    mod = _load_bundled_recipe("feishu_send_message", "wp4_send_countersign")

    # 1. 初始 0/3 会签进度（替换简单指定决策人提示，保留下方可点击按钮）
    card_0 = mod.build_decision_card_2_0(
        {
            "type": "single-choice",
            "correlation_id": "dec_cs_0",
            "question": "确认升级全员会签版本吗？",
            "options": [
                {"key": "A", "label": "同意", "effect": "立即执行", "recommended": True},
                {"key": "B", "label": "暂缓", "effect": "继续观察"},
            ],
            "allowed_operators": ["ou_wt", "ou_jhw", "ou_zs"],
            "allowed_operator_labels": ["汪婷", "纪宏伟", "张三"],
            "require_all": True,
            "countersign_progress": {
                "total": 3,
                "confirmed_count": 0,
                "pending_count": 3,
                "confirmed": [],
                "pending": [
                    {"operator_id": "ou_wt", "label": "汪婷"},
                    {"operator_id": "ou_jhw", "label": "纪宏伟"},
                    {"operator_id": "ou_zs", "label": "张三"},
                ],
                "all_signed": False,
            },
        },
        intro_text="请各位评审",
    )
    top_0 = card_0["body"]["elements"][0]["content"]
    assert "**全员会签（已确认 0/3）**" in top_0
    assert "⏳ **待确认**：汪婷、纪宏伟、张三" in top_0
    assert "✅ **已确认**" not in top_0
    assert "每位指定成员各自提交一次；全员确认后卡片自动锁定。" in top_0
    assert "**指定决策人**" not in top_0
    btns_0 = [el for el in card_0["body"]["elements"] if el.get("tag") == "button"]
    assert len(btns_0) == 2

    # 2. 中间态 1/3 会签进度 + 超大内容体积预算降级
    card_1 = mod.build_decision_card_2_0(
        {
            "type": "choice-and-text",
            "correlation_id": "dec_cs_1",
            "question": "确认升级方案？",
            "why": "背景" * 3000,
            "options": [
                {"key": "A", "label": "同意", "effect": "按计划上线", "recommended": True},
                {"key": "B", "label": "暂缓", "effect": "先观察"},
            ],
            "allowed_operators": ["ou_wt", "ou_jhw", "ou_zs"],
            "allowed_operator_labels": ["汪婷", "纪宏伟", "张三"],
            "require_all": True,
            "countersign_progress": {
                "total": 3,
                "confirmed_count": 1,
                "pending_count": 2,
                "confirmed": [
                    {
                        "operator_id": "ou_wt",
                        "label": "汪婷",
                        "choice_summary": "A · 同意",
                        "selected_keys": ["A"],
                        "text": "",
                    }
                ],
                "pending": [
                    {"operator_id": "ou_jhw", "label": "纪宏伟"},
                    {"operator_id": "ou_zs", "label": "张三"},
                ],
                "all_signed": False,
            },
        },
        intro_text="前言" * 4000,
    )
    assert len(json.dumps(card_1, ensure_ascii=False).encode("utf-8")) <= mod.MAX_CARD_JSON_BYTES
    top_1 = card_1["body"]["elements"][0]["content"]
    assert "**全员会签（已确认 1/3）**" in top_1
    assert "✅ **已确认**：汪婷（A · 同意）" in top_1
    assert "⏳ **待确认**：纪宏伟、张三" in top_1
    assert "每位指定成员各自提交一次；全员确认后卡片自动锁定。" in top_1
    forms_1 = [el for el in card_1["body"]["elements"] if el.get("tag") == "form"]
    assert len(forms_1) == 1


def test_stream_handle_card_action_pending_refreshes_live_card_and_answered_freezes(
    monkeypatch: pytest.MonkeyPatch,
):
    stream_mod = _load_bundled_recipe("feishu_stream_messages", "wp4_stream_countersign")
    send_mod = _load_bundled_recipe("feishu_send_message", "wp4_send_countersign_for_stream")

    ev = types.SimpleNamespace(
        event=types.SimpleNamespace(
            operator=types.SimpleNamespace(
                open_id="ou_wt",
                user_id="u_wt",
                union_id="on_wt",
            ),
            action=types.SimpleNamespace(
                value={"correlation_id": "dec_cs_live", "key": "A"},
                form_value={},
            ),
            context=types.SimpleNamespace(
                open_message_id="om_cs_live",
                open_chat_id="oc_group_cs",
                chat_type="group",
            ),
        )
    )

    live_card = send_mod.build_decision_card_2_0(
        {
            "type": "single-choice",
            "correlation_id": "dec_cs_live",
            "question": "会签测试？",
            "options": [{"key": "A", "label": "同意", "effect": "执行"}],
            "allowed_operators": ["ou_wt", "ou_jhw", "ou_zs"],
            "allowed_operator_labels": ["汪婷", "纪宏伟", "张三"],
            "require_all": True,
            "countersign_progress": {
                "total": 3,
                "confirmed_count": 1,
                "pending_count": 2,
                "confirmed": [{"operator_id": "ou_wt", "label": "汪婷", "choice_summary": "A · 同意"}],
                "pending": [
                    {"operator_id": "ou_jhw", "label": "纪宏伟"},
                    {"operator_id": "ou_zs", "label": "张三"},
                ],
                "all_signed": False,
            },
        }
    )

    def _extract_card(resp):
        if isinstance(resp, dict):
            return (resp.get("toast") or {}), (resp.get("card") or {}).get("data")
        card_obj = getattr(resp, "card", None)
        return (
            {"type": resp.toast.type, "content": resp.toast.content},
            (getattr(card_obj, "data", None) if card_obj is not None else None),
        )

    # 1. status="pending" + updated_card -> 返回活卡原地刷新，绝不冻结
    bus_pending = types.SimpleNamespace(
        _call=lambda _path, _body, timeout=2.3: {
            "ok": True,
            "status": "pending",
            "toast": {"type": "success", "content": "已记录你的确认（1/3），等待其余成员确认"},
            "updated_card": live_card,
        }
    )
    monkeypatch.setattr(stream_mod.FeishuStreamMessages, "bus", property(lambda _self: bus_pending))
    rec = stream_mod.FeishuStreamMessages(params={})
    toast_p, card_p = _extract_card(rec._handle_card_action(ev))
    assert toast_p["type"] == "success"
    assert "1/3" in toast_p["content"]
    assert card_p == live_card
    assert any(el.get("tag") == "button" for el in card_p["body"]["elements"])
    assert card_p["header"]["template"] != "green"

    # 2. status="answered" -> 返回冻结态卡片并展示全员汇总结果（无交互组件）
    bus_answered = types.SimpleNamespace(
        _call=lambda _path, _body, timeout=2.3: {
            "ok": True,
            "status": "answered",
            "toast": {"type": "success", "content": "全员已确认（3/3），决策已落盘"},
            "resolved_summary": {
                "answer_text": "【answer】全员会签完成（3/3）：\n- 汪婷：A · 同意\n- 纪宏伟：A · 同意\n- 张三：A · 同意",
                "answered_by": "汪婷、纪宏伟、张三",
                "answered_at": "2026-12-30T18:20:00+08:00",
            },
        }
    )
    monkeypatch.setattr(stream_mod.FeishuStreamMessages, "bus", property(lambda _self: bus_answered))
    toast_a, card_a = _extract_card(rec._handle_card_action(ev))
    assert toast_a["type"] == "success"
    assert "3/3" in toast_a["content"]
    assert card_a is not None
    assert card_a["header"]["template"] == "green"
    assert card_a["header"]["title"]["content"] == "已提交决策"
    assert card_a["config"]["wide_screen_mode"] is True
    assert card_a["config"]["width_mode"] == "fill"
    assert all(el.get("tag") in {"markdown", "hr"} for el in card_a["body"]["elements"])
    card_a_text = json.dumps(card_a, ensure_ascii=False)
    assert "【answer】" not in card_a_text
    assert "全员会签完成（3/3）" in card_a_text
    assert "确认人：汪婷、纪宏伟、张三" in card_a_text
    assert "2026-12-30 18:20" in card_a_text
    assert "T18:20:00+08:00" not in card_a_text


def test_frozen_card_hides_raw_open_id_strips_answer_prefix_and_formats_layout(
    monkeypatch: pytest.MonkeyPatch,
):
    send_mod = _load_bundled_recipe("feishu_send_message", "wp4_send_frozen_polish")
    stream_mod = _load_bundled_recipe("feishu_stream_messages", "wp4_stream_frozen_polish")

    # 1. send_mod.build_frozen_card_2_0：raw open_id 绝不露出、剥离 【answer】、分层展示原问题/方案/说明/时间
    frozen_no_name = send_mod.build_frozen_card_2_0(
        status="answered",
        summary_text="【answer】A · 每周推送确认卡再切 —— 将情报任务改为每周一次，确认后再切默认模型",
        question="每周更新模型评价和排行后，本机默认模型配置按哪种方式更新？",
        answered_by="ou_50163e43de5639cce221ece1d5fc9397",
        answered_at="2026-12-30T22:26:01+08:00",
    )
    raw_json_no_name = json.dumps(frozen_no_name, ensure_ascii=False)
    assert frozen_no_name["config"]["wide_screen_mode"] is True
    assert frozen_no_name["config"]["width_mode"] == "fill"
    assert frozen_no_name["header"]["title"]["content"] == "已提交决策"
    assert frozen_no_name["header"]["template"] == "green"
    assert "ou_50163e43de5639cce221ece1d5fc9397" not in raw_json_no_name
    assert "【answer】" not in raw_json_no_name
    assert "T22:26:01+08:00" not in raw_json_no_name
    assert "**原问题**：每周更新模型评价和排行后" in raw_json_no_name
    assert "**已选方案**：A · 每周推送确认卡再切" in raw_json_no_name
    assert "<font color='grey'>将情报任务改为每周一次" in raw_json_no_name
    assert any(el.get("tag") == "hr" for el in frozen_no_name["body"]["elements"])
    assert "提交时间：2026-12-30 22:26" in raw_json_no_name
    assert "确认人：" not in raw_json_no_name

    # 2. 有真实中文姓名时，单行优雅展示「确认人：蔡佳 ｜ 2026-12-30 22:26」
    frozen_named = send_mod.build_frozen_card_2_0(
        status="answered",
        summary_text="【answer】A · 同意 —— 立即执行",
        question="确认发布？",
        answered_by="蔡佳",
        answered_at="2026-12-30T22:26:01+08:00",
        note="今晚发",
    )
    raw_json_named = json.dumps(frozen_named, ensure_ascii=False)
    assert "**补充说明**：今晚发" in raw_json_named
    assert "确认人：蔡佳 ｜ 2026-12-30 22:26" in raw_json_named

    # 3. stream_mod._resolve_user_name 优先使用 chat_members 接口解析并缓存真实姓名，并注入 card_action payload
    rec = stream_mod.FeishuStreamMessages(params={})
    member_calls = []

    class _FakeChatMembers:
        def get(self, req):
            member_calls.append(req)
            return types.SimpleNamespace(
                success=lambda: True,
                data=types.SimpleNamespace(
                    items=[
                        types.SimpleNamespace(member_id="ou_50163e43de5639cce221ece1d5fc9397", name="蔡佳"),
                        types.SimpleNamespace(member_id="ou_wt", name="汪婷"),
                    ]
                ),
            )

    rec._api = types.SimpleNamespace(
        im=types.SimpleNamespace(v1=types.SimpleNamespace(chat_members=_FakeChatMembers())),
        contact=types.SimpleNamespace(v3=types.SimpleNamespace(user=types.SimpleNamespace(get=lambda _r: None))),
    )
    seen_payloads = []
    fake_bus = types.SimpleNamespace(
        _call=lambda _path, body, timeout=2.3: (
            seen_payloads.append(body)
            or {
                "ok": True,
                "status": "answered",
                "toast": {"type": "success", "content": "已提交决策 A"},
                "frozen_card": frozen_named,
                "resolved_summary": {
                    "question": "确认发布？",
                    "answer_text": "【answer】A · 同意 —— 立即执行",
                    "answered_by": "蔡佳",
                    "display_actor": "蔡佳",
                    "answered_at": "2026-12-30T22:26:01+08:00",
                },
            }
        )
    )
    monkeypatch.setattr(stream_mod.FeishuStreamMessages, "bus", property(lambda _self: fake_bus))

    ev = types.SimpleNamespace(
        event=types.SimpleNamespace(
            operator=types.SimpleNamespace(
                open_id="ou_50163e43de5639cce221ece1d5fc9397",
                user_id="u_cj",
                union_id="on_cj",
            ),
            action=types.SimpleNamespace(value={"correlation_id": "dec_echo_1", "key": "A"}, form_value={}),
            context=types.SimpleNamespace(open_message_id="om_1", open_chat_id="oc_chat_1", chat_type="p2p"),
        )
    )
    resp = rec._handle_card_action(ev)
    assert len(seen_payloads) == 1
    assert seen_payloads[0]["operator"]["display_name"] == "蔡佳"
    assert len(member_calls) == 1
    # 缓存命中：同群另一成员汪婷零额外 API 调用直接解析
    assert rec._resolve_user_name("ou_wt", chat_id="oc_chat_1") == "汪婷"
    assert len(member_calls) == 1
    card_data = resp["card"]["data"] if isinstance(resp, dict) else resp.card.data
    assert card_data == frozen_named
