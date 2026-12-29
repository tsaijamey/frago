#!/usr/bin/env python3
# frago-recipe/1
# 本文件由 frago recipe create 生成。能力建在基类 Recipe 上，
# 落点、消息、跨模块调用、页面发布都走基类。规范：frago book recipe-creation
# /// script
# requires-python = ">=3.9"
# dependencies = ["lark-oapi"]
# ///
"""飞书消息的流式入口：一条 WebSocket 长连接，来一条走一条（支持群聊、1v1 私聊与卡片回调）。

飞书上有人 @ 了机器人、正文里提了 frago、或者在 1v1 私聊（p2p）中发消息，
这句话要在几秒内到 PA 手上。
本模块是 frago 服务端 `IngestionScheduler` 的 feishu 渠道 **stream 源**：
被当成常驻子进程拉起，订阅 `im.message.receive_v1` 与 `card.action.trigger`，
每收到一条「该交给 PA」的消息，就往真 stdout 打一行 JSON，进程不退出。
服务端逐行读这一行，接着做去重、分类、入 PA 队列。

**stdout 是协议，不是日志。** lark-oapi 内部直接 `print()` 到 `sys.stdout`
（不走 logging），建连时就有一片。所以 `mode_stream` 在致命前置之后、
第一次触碰 lark_oapi 之前把 `sys.stdout` 指向 `sys.stderr`，另存一份真 stdout 句柄，
只用来写消息行。

凭证只走 FRAGO_SECRETS 这一条路，由平台注入。
"""

# ruff: noqa: UP017
import contextlib
import json
import os
import re
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

from frago_recipe import BusUnavailable, Recipe, RecipeFailed, export

#: 进程内名录读-改-写互斥锁（叠加 self.lock 跨进程文件锁）。
_DIRECTORY_THREAD_LOCK = threading.Lock()

# 飞书是国内服务，出口可能经过代理。
# 仅清理代理环境变量还不够：Python 的 requests / urllib 在无环境变量时会回退读取
# 操作系统级代理（macOS/Windows 系统代理），必须同时把飞书域名写入 NO_PROXY 兜底。
# 以上操作必须在引入 lark_oapi 之前完成。
for _leaked in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY",
                "http_proxy", "https_proxy", "all_proxy"):
    os.environ.pop(_leaked, None)
_NO_PROXY_REQUIRED = (
    "open.feishu.cn",
    ".feishu.cn",
    "feishu.cn",
    "open.larksuite.com",
    ".larksuite.com",
    "localhost",
    "127.0.0.1",
    "::1",
)
_existing_no_proxy = [
    item.strip()
    for key in ("NO_PROXY", "no_proxy")
    for item in os.environ.get(key, "").split(",")
    if item.strip()
]
_merged_no_proxy = ",".join(dict.fromkeys([*_existing_no_proxy, *_NO_PROXY_REQUIRED]))
os.environ["NO_PROXY"] = _merged_no_proxy
os.environ["no_proxy"] = _merged_no_proxy

#: 飞书开放平台（取 bot open_id 与实时拉取群列表走 urllib，均受上方 NO_PROXY 兜底保护）。
FEISHU_TOKEN_URL = "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal"
FEISHU_BOT_INFO_URL = "https://open.feishu.cn/open-apis/bot/v3/info"
FEISHU_CHATS_LIST_URL = "https://open.feishu.cn/open-apis/im/v1/chats"
FEISHU_MESSAGES_LIST_URL = "https://open.feishu.cn/open-apis/im/v1/messages"

#: 拿不到正文的消息类型，退化成一个占位。未知类型退化成 `[<msg_type>]`。
PLACEHOLDER_MAP = {
    "sticker": "[表情包]",
    "audio": "[音频]",
    "media": "[视频]",
    "folder": "[文件夹]",
    "share_chat": "[分享群名片]",
    "share_user": "[分享个人名片]",
    "location": "[位置]",
    "video_chat": "[视频会议]",
    "todo": "[待办]",
    "vote": "[投票]",
    "merge_forward": "[合并转发]",
    "hongbao": "[红包]",
}

DEFAULT_P2P_POLICY = {
    "enabled": True,
    "require_keyword": False,
    "whitelist_mode": "open",
    "whitelist_open_ids": [],
}


def _safe_str(val) -> str:
    return str(val or "").strip()


def build_card_action_event(event, *, secret_profile: str = "") -> dict:
    """将飞书 `card.action.trigger` 事件载荷提取为标准化 `card_action` 字典（契约 §3.3）。"""
    ev = getattr(event, "event", event)
    operator = getattr(ev, "operator", None)
    action = getattr(ev, "action", None)
    context = getattr(ev, "context", None)

    raw_value = getattr(action, "value", None)
    if isinstance(raw_value, str):
        try:
            raw_value = json.loads(raw_value)
        except json.JSONDecodeError:
            raw_value = {"raw": raw_value}
    if not isinstance(raw_value, dict):
        raw_value = {}

    raw_form = getattr(action, "form_value", None)
    if isinstance(raw_form, str):
        try:
            raw_form = json.loads(raw_form)
        except json.JSONDecodeError:
            raw_form = {}
    if not isinstance(raw_form, dict):
        raw_form = {}

    chat_type = _safe_str(
        getattr(context, "chat_type", "")
        or getattr(ev, "chat_type", "")
        or raw_value.get("chat_type")
    )
    resolved_profile = _safe_str(secret_profile)

    correlation_id = _safe_str(
        raw_value.get("correlation_id") or raw_form.get("correlation_id")
    )

    selected_keys: list[str] = []
    if raw_value.get("key"):
        selected_keys.append(_safe_str(raw_value.get("key")))
    form_keys = raw_form.get("selected_keys") or raw_form.get("selected_key")
    if isinstance(form_keys, list):
        for item in form_keys:
            s = _safe_str(item)
            if s and s not in selected_keys:
                selected_keys.append(s)
    elif isinstance(form_keys, str) and form_keys.strip():
        s = form_keys.strip()
        if s not in selected_keys:
            selected_keys.append(s)

    if _safe_str(raw_value.get("action")) == "cancel_auto_select":
        action_kind = "cancel_auto_select"
        text = ""
    elif raw_value.get("suggestion_text") is not None:
        action_kind = "suggestion"
        text = _safe_str(raw_value.get("suggestion_text"))
    elif raw_form:
        action_kind = "form"
        text = _safe_str(raw_form.get("answer_text") or raw_form.get("note"))
    else:
        action_kind = "select"
        text = _safe_str(raw_value.get("text"))

    return {
        "type": "card_action",
        "channel": "feishu",
        "secret_profile": resolved_profile,
        "correlation_id": correlation_id,
        "operator": {
            "open_id": _safe_str(getattr(operator, "open_id", "")),
            "user_id": _safe_str(getattr(operator, "user_id", "")),
            "union_id": _safe_str(getattr(operator, "union_id", "")),
        },
        "context": {
            "open_message_id": _safe_str(getattr(context, "open_message_id", "")),
            "open_chat_id": _safe_str(getattr(context, "open_chat_id", "")),
            "chat_type": chat_type,
        },
        "submission": {
            "action_kind": action_kind,
            "selected_keys": selected_keys,
            "text": text,
            "raw_value": dict(raw_value),
            "raw_form_value": raw_form,
        },
        "triggered_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }


_RAW_OPERATOR_ID_RE = re.compile(
    r"^(?:ou_|on_|oc_|om_|cli_|u_[0-9a-zA-Z]{6,}|[0-9a-f]{16,})",
    re.IGNORECASE,
)
_INTERNAL_OPERATOR_SENTINELS = frozenset(
    {"channel_user", "human", "system", "system_ttl", "unknown"}
)


def _is_raw_operator_id(val: str) -> bool:
    s = _safe_str(val)
    if not s:
        return True
    if s.lower() in _INTERNAL_OPERATOR_SENTINELS:
        return True
    return bool(_RAW_OPERATOR_ID_RE.match(s))


def _clean_operator_name(raw_actor: str) -> str:
    s = _safe_str(raw_actor)
    if not s:
        return ""
    if "、" in s:
        parts = [p.strip() for p in s.split("、") if p.strip() and not _is_raw_operator_id(p)]
        return "、".join(parts)
    return "" if _is_raw_operator_id(s) else s


def _format_frozen_timestamp(raw_ts: str) -> str:
    s = _safe_str(raw_ts)
    if not s:
        return ""
    m = re.match(r"^(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2})", s)
    if m:
        return f"{m.group(1)} {m.group(2)}"
    return s


def _sanitize_frozen_text(text: str) -> str:
    s = _safe_str(text)
    if not s:
        return ""
    s = re.sub(r"^\s*【answer】\s*", "", s)
    s = re.sub(r"\bou_[0-9a-zA-Z]{8,}\b", "", s)
    s = re.sub(r"(?i)\bWebUI\b", "工作台", s)
    s = re.sub(r"[ \t]{2,}", " ", s)
    return s.strip()


def build_frozen_card(resolved_summary: dict | None, status: str = "answered") -> dict:
    """构建冻结态只读 Card 2.0 兜底（满宽、剥离协议前缀、绝不露出 open_id）。"""
    summary = resolved_summary if isinstance(resolved_summary, dict) else {}
    raw_answer = _sanitize_frozen_text(summary.get("answer_text"))
    question = _safe_str(summary.get("question"))
    raw_actor = _safe_str(summary.get("display_actor") or summary.get("answered_by"))
    clean_actor = _clean_operator_name(raw_actor)
    clean_time = _format_frozen_timestamp(_safe_str(summary.get("answered_at")))

    st = _safe_str(status or "answered").lower()
    if st == "resolved":
        st = "answered"

    if st == "answered":
        title, template = "已提交决策", "green"
    elif st == "auto_selected":
        title, template = "已按倒计时自动选择", "turquoise"
    elif st == "rejected":
        title, template = "已驳回决策", "grey"
    elif st == "expired":
        title, template = "决策卡已过期", "grey"
    else:
        title, template = "本卡已失效", "grey"

    elements: list[dict] = []
    if question and question != title:
        elements.append({"tag": "markdown", "content": f"**原问题**：{question[:240]}"})

    if st == "answered" and raw_answer:
        if raw_answer.startswith("全员会签完成"):
            raw_lines = [ln.strip() for ln in raw_answer.splitlines() if ln.strip()]
            md_lines = [f"**{raw_lines[0].rstrip('：:')}**"]
            for ln in raw_lines[1:]:
                m = re.match(r"^-\s*([^：:]+)[：:](.*)$", ln)
                if m:
                    who = _clean_operator_name(m.group(1)) or m.group(1).strip()
                    md_lines.append(f"- **{who}**：{m.group(2).strip()}")
                else:
                    md_lines.append(ln)
            body_md = "\n".join(md_lines)
        else:
            blocks = [b.strip() for b in re.split(r"\n{2,}", raw_answer) if b.strip()]
            head = blocks[0] if blocks else ""
            extra_note = "\n".join(blocks[1:]) if len(blocks) > 1 else ""
            if " —— " in head:
                lbl, eff = (p.strip() for p in head.split(" —— ", 1))
                parts = [f"**已选方案**：{lbl}", f"<font color='grey'>{eff}</font>"]
                if extra_note:
                    parts.append(f"**补充说明**：{extra_note}")
                body_md = "\n".join(parts)
            elif " · " in head:
                parts = [f"**已选方案**：{head}"]
                if extra_note:
                    parts.append(f"**补充说明**：{extra_note}")
                body_md = "\n".join(parts)
            else:
                body_md = f"**已提交内容**\n{raw_answer}"
    elif raw_answer:
        body_md = raw_answer
    elif st == "auto_selected":
        body_md = "已按倒计时自动采纳可逆推荐项。"
    else:
        body_md = "已确认本次决策。" if st == "answered" else f"当前状态：{st}"

    elements.append({"tag": "markdown", "content": body_md})

    meta_text = ""
    if clean_actor and clean_time:
        if len(clean_actor) <= 10:
            meta_text = f"确认人：{clean_actor} ｜ {clean_time}"
        else:
            meta_text = f"确认人：{clean_actor}\n提交时间：{clean_time}"
    elif clean_actor:
        meta_text = f"确认人：{clean_actor}"
    elif clean_time:
        meta_text = f"提交时间：{clean_time}"

    if meta_text:
        elements.append({"tag": "hr"})
        elements.append(
            {
                "tag": "markdown",
                "text_size": "notation",
                "content": f"<font color='grey'>{meta_text}</font>",
            }
        )

    return {
        "schema": "2.0",
        "config": {
            "update_multi": True,
            "wide_screen_mode": True,
            "width_mode": "fill",
        },
        "header": {
            "title": {"tag": "plain_text", "content": title},
            "template": template,
        },
        "body": {
            "elements": elements,
        },
    }


def _build_card_trigger_response(toast_type: str, toast_content: str, card_dict: dict | None = None):
    """构造飞书 P2CardActionTriggerResponse（若 SDK 模型不可用则回落为 dict）。"""
    try:
        from lark_oapi.event.callback.model.p2_card_action_trigger import (
            CallBackCard,
            CallBackToast,
            P2CardActionTriggerResponse,
        )

        toast = CallBackToast()
        toast.type = toast_type
        toast.content = toast_content
        resp = P2CardActionTriggerResponse()
        resp.toast = toast
        if card_dict is not None:
            card = CallBackCard()
            card.type = "raw"
            card.data = card_dict
            resp.card = card
        return resp
    except Exception:  # noqa: BLE001
        out = {"toast": {"type": toast_type, "content": toast_content}}
        if card_dict is not None:
            out["card"] = {"type": "raw", "data": card_dict}
        return out


class _SilentUnsubscribedEventDispatcher:
    """静默忽略未订阅的飞书事件（如已读回执/表情回应），返回 None（HTTP 200 ACK）且零错误日志。"""

    def __init__(self, inner) -> None:
        self._inner = inner
        self._total_ignored = 0
        self._ignored_by_type: dict[str, int] = {}

    def _event_identity(self, payload: bytes) -> tuple[str, str]:
        try:
            raw = json.loads(payload.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError, TypeError):
            return "", ""
        if not isinstance(raw, dict):
            return "", ""
        if raw.get("schema"):
            hdr = raw.get("header")
            ev_type = str(hdr.get("event_type") or "").strip() if isinstance(hdr, dict) else ""
            return (f"p2.{ev_type}" if ev_type else ""), ev_type
        if raw.get("uuid"):
            ev = raw.get("event")
            ev_type = str(ev.get("type") or "").strip() if isinstance(ev, dict) else ""
            return (f"p1.{ev_type}" if ev_type else ""), ev_type
        return "", ""

    def _do_without_validation(self, payload: bytes):
        event_key, event_type = self._event_identity(payload)
        cb_map = getattr(self._inner, "_callback_processor_map", None) or {}
        ev_map = getattr(self._inner, "_processorMap", None) or {}
        if not event_key or (event_key not in cb_map and event_key not in ev_map):
            self._total_ignored += 1
            bucket = event_type or event_key or "unknown"
            if bucket in self._ignored_by_type or len(self._ignored_by_type) < 256:
                self._ignored_by_type[bucket] = self._ignored_by_type.get(bucket, 0) + 1
            else:
                self._ignored_by_type["_other"] = self._ignored_by_type.get("_other", 0) + 1
            return None
        return self._inner._do_without_validation(payload)

    def do_without_validation(self, payload: bytes):
        return self._do_without_validation(payload)

    def stats(self) -> dict:
        return {
            "total_ignored": self._total_ignored,
            "by_event_type": dict(self._ignored_by_type),
        }

    def __getattr__(self, name: str):
        return getattr(self._inner, name)


class FeishuStreamMessages(Recipe):
    """飞书长连接消息流：命中的消息一行 JSON 打到真 stdout，进程常驻。"""

    name = "feishu_stream_messages"
    version = "2.1.0"

    default_mode = "stream"

    #: 仅用于历史查询模式（read_group_messages）的参数；未传 mode 时若携带则拦截，
    #: 避免误落入常驻 stream 长连接拖死调用并抢占飞书事件流（#171）。
    _QUERY_ONLY_PARAMS = (
        "chat_id",
        "days",
        "max_pages_per_chat",
        "page_size",
        "save_snapshot",
        "limit",
        "sort_type",
        "max_pages",
    )

    #: 只读读取控制台策略（底座未就绪或控制台未运行时自动降级默认策略）。
    imports = {
        "feishu_console": ("status",),
    }

    def __init__(self, params: dict | None = None):
        super().__init__(params)
        self._wire = None
        self._bot_open_id = ""
        self._p2p_policy: dict = dict(DEFAULT_P2P_POLICY)
        self._chat_bindings: dict = {}
        self._api = None
        self._chat_name_cache: dict[str, tuple[float, str]] = {}
        self._chat_name_cache_ttl = 300.0
        self._user_name_cache: dict[str, tuple[float, str]] = {}
        self._user_name_cache_ttl = 600.0
        self._user_name_miss_ttl = 300.0

    # ── stream ─────────────────────────────────────────────────────────────

    def mode_stream(self) -> dict:
        """订阅 im.message.receive_v1 与 card.action.trigger，进程常驻。"""
        raw_mode = str(self.params.get("mode") or "").strip()
        if not raw_mode:
            matched_query_params = [
                k
                for k in self._QUERY_ONLY_PARAMS
                if k in self.params and self.params[k] not in (None, "")
            ]
            if matched_query_params:
                raise self.fail(
                    f"未指定 mode 但传入了历史查询参数 {', '.join(matched_query_params)}，"
                    '已拦截以避免误启动常驻 stream 长连接；请显式指定 "mode": "read_group_messages"。'
                )

        landing = self.data_dir

        app_id, app_secret = self._load_credentials()
        self._bot_open_id = self._fetch_bot_open_id(app_id, app_secret)

        self._open_wire()
        self.log(f"落点 {landing}")
        self.log(f"bot_open_id={self._bot_open_id}")

        self._p2p_policy, self._chat_bindings = self._load_console_policy()
        self.log(
            f"策略来源=feishu_console "
            f"p2p_enabled={self._p2p_policy.get('enabled')} "
            f"p2p_whitelist_mode={self._p2p_policy.get('whitelist_mode')} "
            f"p2p_require_keyword={self._p2p_policy.get('require_keyword')}"
        )

        import lark_oapi as lark

        self._api = self._build_api_client(app_id, app_secret)
        builder = (
            lark.EventDispatcherHandler.builder("", "")
            .register_p2_im_message_receive_v1(self._on_message)
        )
        if hasattr(builder, "register_p2_card_action_trigger"):
            builder = builder.register_p2_card_action_trigger(self._on_card_action)
        else:
            self.warn("当前 lark-oapi 版本不支持 register_p2_card_action_trigger，卡片回调已降级跳过")
        dispatcher = _SilentUnsubscribedEventDispatcher(builder.build())

        ws_client = lark.ws.Client(
            app_id, app_secret,
            event_handler=dispatcher,
            log_level=lark.LogLevel.INFO,
        )

        self.log("建立长连接，等待 im.message.receive_v1 / card.action.trigger …")
        ws_client.start()
        return {}

    # ── directory ──────────────────────────────────────────────────────────

    @export
    def mode_directory(self) -> dict:
        """实时拉取当前飞书应用所在群列表，按 app_id 隔离并备份清理旧组织残留；断网时降级读本地账本。"""
        book = self._read_directory()
        app_id, app_secret = self._peek_credentials()
        if not app_id or not app_secret:
            chats = book.get("chats") or []
            senders = book.get("senders") or []
            return {
                "chats": chats,
                "senders": senders,
                "chat_count": len(chats),
                "sender_count": len(senders),
                "app_id": app_id,
                "source": "cache_fallback",
                "live_chat_count": 0,
                "pruned_legacy_count": 0,
                "backup_file": "",
            }

        try:
            live_chats = self._fetch_live_chats(app_id, app_secret)
        except Exception as err:  # noqa: BLE001
            self.warn(f"实时拉取飞书群列表失败，降级使用本地名录：{err}")
            chats = book.get("chats") or []
            senders = book.get("senders") or []
            return {
                "chats": chats,
                "senders": senders,
                "chat_count": len(chats),
                "sender_count": len(senders),
                "app_id": app_id,
                "source": "cache_fallback",
                "live_chat_count": 0,
                "pruned_legacy_count": 0,
                "backup_file": "",
            }

        reconciled = self._reconcile_directory_with_live(book, app_id, live_chats)
        chats = reconciled["chats"]
        senders = reconciled["senders"]
        return {
            "chats": chats,
            "senders": senders,
            "chat_count": len(chats),
            "sender_count": len(senders),
            "app_id": app_id,
            "source": "live",
            "live_chat_count": len(live_chats),
            "pruned_legacy_count": reconciled["pruned_legacy_count"],
            "backup_file": reconciled["backup_file"],
        }

    @export
    def mode_read_group_messages(self) -> dict:
        """直接调飞书接口读取当前机器人「已在群」的全部历史消息（默认取飞书允许的最大时间范围）。"""
        app_id, app_secret = self._load_credentials()
        target_chat_id = str(self.params.get("chat_id") or "").strip()
        days_raw = self.params.get("days")
        days: int | None = None
        if isinstance(days_raw, float) and not days_raw.is_integer():
            raise self.fail(f"days 参数必须是正整数或留空/max，收到 {days_raw!r}")
        if days_raw not in (None, "", 0, "0", "max", "all"):
            try:
                days = max(1, int(days_raw))
            except (TypeError, ValueError) as err:
                raise self.fail(f"days 参数必须是正整数或留空/max，收到 {days_raw!r}") from err

        try:
            max_pages = max(1, min(40, int(self.params.get("max_pages_per_chat") or 10)))
        except (TypeError, ValueError):
            max_pages = 10
        try:
            page_size = max(1, min(50, int(self.params.get("page_size") or 50)))
        except (TypeError, ValueError):
            page_size = 50

        token = self._fetch_tenant_token(app_id, app_secret)
        if target_chat_id:
            # 指定单个会话时优先从本地名录读取名称与真实 chat_type，严禁硬写 "group"（B11）
            cached_name = target_chat_id
            cached_chat_type = ""
            try:
                book = self._read_directory()
                for c in book.get("chats") or []:
                    if isinstance(c, dict) and c.get("chat_id") == target_chat_id:
                        cached_name = str(c.get("name") or target_chat_id)
                        raw_ctype = str(c.get("chat_type") or "").strip()
                        if raw_ctype in ("p2p", "group"):
                            cached_chat_type = raw_ctype
                        break
            except Exception:
                pass
            if not cached_chat_type:
                explicit_ctype = str(self.params.get("chat_type") or "").strip()
                cached_chat_type = explicit_ctype if explicit_ctype in ("p2p", "group") else "unknown"
            groups = [{"chat_id": target_chat_id, "name": cached_name, "chat_type": cached_chat_type}]
        else:
            groups = self._fetch_live_chats(app_id, app_secret, token=token)

        now_ts = int(datetime.now(timezone.utc).timestamp())
        start_time = str(now_ts - days * 86400) if days else ""
        end_time = str(now_ts)

        results = []
        total_messages = 0
        errors = []
        for g in groups:
            cid = g["chat_id"]
            gname = g.get("name") or cid
            gtype = str(g.get("chat_type") or "").strip() or "unknown"
            try:
                msgs, has_more = self._fetch_chat_messages(
                    token=token,
                    chat_id=cid,
                    start_time=start_time,
                    end_time=end_time,
                    page_size=page_size,
                    max_pages=max_pages,
                )
                total_messages += len(msgs)
                results.append({
                    "chat_id": cid,
                    "name": gname,
                    "chat_type": gtype,
                    "message_count": len(msgs),
                    "has_more": has_more,
                    "messages": msgs,
                })
            except Exception as err:  # noqa: BLE001
                err_msg = str(err)
                errors.append({"chat_id": cid, "name": gname, "error": err_msg})
                results.append({
                    "chat_id": cid,
                    "name": gname,
                    "chat_type": gtype,
                    "message_count": 0,
                    "has_more": False,
                    "error": err_msg,
                    "messages": [],
                })

        payload = {
            "source": "live",
            "app_id": app_id,
            "window": f"last_{days}_days" if days else "feishu_max",
            "fetched_at": datetime.now(timezone.utc).isoformat(),
            "group_count": len(results),
            "total_messages": total_messages,
            "error_count": len(errors),
            "errors": errors,
            "groups": results,
        }

        if self.params.get("save_snapshot", True):
            snap_name = self._snapshot_filename()
            try:
                self.store.write_json(payload, snap_name)
                payload["snapshot_file"] = snap_name
            except (RecipeFailed, OSError) as err:
                self.warn(f"保存群消息快照失败：{err}")

        return payload

    # ── stdout 这条道 ──────────────────────────────────────────────────────

    def _open_wire(self) -> None:
        self._wire = sys.stdout
        sys.stdout = sys.stderr

    def _send(self, payload: dict) -> None:
        self._wire.write(json.dumps(payload, ensure_ascii=False) + "\n")
        self._wire.flush()

    # ── 前置 ───────────────────────────────────────────────────────────────

    def _peek_credentials(self) -> tuple[str, str]:
        raw = (os.environ.get("FRAGO_SECRETS") or "").strip() or "{}"
        try:
            secrets = json.loads(raw)
        except json.JSONDecodeError:
            secrets = {}
        if not isinstance(secrets, dict):
            secrets = {}
        return (
            str(secrets.get("app_id") or "").strip(),
            str(secrets.get("app_secret") or "").strip(),
        )

    def _load_credentials(self) -> tuple:
        app_id, app_secret = self._peek_credentials()
        missing = [k for k, v in (("app_id", app_id), ("app_secret", app_secret)) if not v]
        if missing:
            raise self.fail(
                f"飞书鉴权凭证未配置，缺 {'、'.join(missing)}（需要 app_id 与 app_secret）。"
                f"必须通过「飞书控制台 (feishu_console)」页面配置鉴权信息，"
                f"平台会通过 FRAGO_SECRETS 注入；本配方不再读取 config.json。"
            )
        return app_id, app_secret

    def _fetch_tenant_token(self, app_id: str, app_secret: str) -> str:
        req = urllib.request.Request(
            FEISHU_TOKEN_URL,
            data=json.dumps({"app_id": app_id, "app_secret": app_secret}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            body = json.loads(resp.read().decode("utf-8"))
        token = (body.get("tenant_access_token") or "").strip()
        if not token:
            raise self.fail("飞书没有发回 tenant_access_token，请检查 app_id/app_secret 是否对得上")
        return token

    def _fetch_live_chats(
        self, app_id: str, app_secret: str, max_pages: int = 10, token: str = ""
    ) -> list[dict]:
        """调用飞书 im/v1/chats 分页拉取当前机器人所在的全部群列表。"""
        from urllib.parse import urlencode

        token = token or self._fetch_tenant_token(app_id, app_secret)
        live: list[dict] = []
        seen: set[str] = set()
        page_token = ""
        for _ in range(max_pages):
            params = {"page_size": 100}
            if page_token:
                params["page_token"] = page_token
            url = f"{FEISHU_CHATS_LIST_URL}?{urlencode(params)}"
            req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
            with urllib.request.urlopen(req, timeout=10) as resp:
                body = json.loads(resp.read().decode("utf-8"))
            if body.get("code", 0) != 0:
                raise RuntimeError(f"im/v1/chats 返回错误 code={body.get('code')} msg={body.get('msg')}")
            data = body.get("data") or {}
            for item in data.get("items") or []:
                if not isinstance(item, dict):
                    continue
                cid = str(item.get("chat_id") or "").strip()
                if not cid or cid in seen:
                    continue
                seen.add(cid)
                name = str(item.get("name") or "").strip() or cid
                live.append({
                    "chat_id": cid,
                    "name": name,
                    "chat_type": "group",
                })
            if not data.get("has_more"):
                break
            page_token = str(data.get("page_token") or "").strip()
            if not page_token:
                break
        return live

    @staticmethod
    def _strip_feishu_font_tags(text: str) -> str:
        return re.sub(r"</?font[^>]*>", "", str(text or "")).strip()

    @classmethod
    def _extract_text_obj(cls, obj) -> str:
        if isinstance(obj, str):
            return cls._strip_feishu_font_tags(obj)
        if isinstance(obj, dict):
            raw = obj.get("content")
            if raw is None:
                raw = obj.get("text")
            if raw is None:
                raw = obj.get("user_name")
            return cls._strip_feishu_font_tags(raw or "")
        return ""

    @classmethod
    def _walk_card_elements(cls, elements, out_lines: list[str]) -> None:
        if not isinstance(elements, list):
            return
        for item in elements:
            if isinstance(item, list):
                # 飞书 im/v1/messages 历史接口有时会把卡片拍平为 [[{tag, text}, ...]]
                segs: list[str] = []
                for sub in item:
                    if not isinstance(sub, dict):
                        continue
                    sub_tag = str(sub.get("tag") or "").lower()
                    sub_txt = cls._extract_text_obj(sub)
                    if not sub_txt:
                        continue
                    if sub_tag == "button":
                        segs.append(f"[按钮: {sub_txt}]")
                    else:
                        segs.append(sub_txt)
                joined = " ".join(segs).strip()
                if joined:
                    out_lines.append(joined)
                continue

            if not isinstance(item, dict):
                continue

            tag = str(item.get("tag") or "").lower()

            if tag in ("markdown", "lark_md", "plain_text", "text"):
                txt = cls._extract_text_obj(item)
                if txt:
                    out_lines.append(txt)
            elif tag == "div":
                txt = cls._extract_text_obj(item.get("text"))
                if txt:
                    out_lines.append(txt)
                for field in item.get("fields") or []:
                    if isinstance(field, dict):
                        ft = cls._extract_text_obj(field.get("text"))
                        if ft:
                            out_lines.append(ft)
            elif tag == "table":
                cols = [c for c in (item.get("columns") or []) if isinstance(c, dict)]
                col_order = [
                    (str(c.get("name") or ""), str(c.get("display_name") or c.get("name") or ""))
                    for c in cols
                    if c.get("name")
                ]
                for row in item.get("rows") or []:
                    if not isinstance(row, dict):
                        continue
                    cells: list[str] = []
                    if col_order:
                        for cname, dname in col_order:
                            val = cls._extract_text_obj(row.get(cname))
                            if val:
                                cells.append(f"{dname}: {val}" if dname else val)
                    else:
                        for k, v in row.items():
                            val = cls._extract_text_obj(v)
                            if val:
                                cells.append(f"{k}: {val}")
                    if cells:
                        out_lines.append(" | ".join(cells))
            elif tag == "collapsible_panel":
                p_header = item.get("header")
                if isinstance(p_header, dict):
                    p_title = cls._extract_text_obj(p_header.get("title"))
                    if p_title:
                        out_lines.append(p_title)
                cls._walk_card_elements(item.get("elements") or [], out_lines)
            elif tag == "button":
                btn_txt = cls._extract_text_obj(item.get("text")) or cls._extract_text_obj(item)
                if btn_txt:
                    out_lines.append(f"[按钮: {btn_txt}]")
            elif tag == "column_set":
                for col in item.get("columns") or []:
                    if isinstance(col, dict):
                        cls._walk_card_elements(col.get("elements") or [], out_lines)
            elif tag == "action":
                cls._walk_card_elements(item.get("actions") or [], out_lines)
            elif tag in ("column", "note", "form", "container"):
                cls._walk_card_elements(item.get("elements") or [], out_lines)
            else:
                if isinstance(item.get("elements"), list):
                    cls._walk_card_elements(item.get("elements"), out_lines)
                else:
                    txt = cls._extract_text_obj(item)
                    if txt:
                        out_lines.append(txt)

    @classmethod
    def _extract_interactive_card_text(cls, body: dict) -> str:
        """解析飞书 interactive 卡片（兼容 Card 2.0、Card 1.0 与历史接口拍平格式）。"""
        lines: list[str] = []

        header = body.get("header")
        if isinstance(header, dict):
            h_title = cls._extract_text_obj(header.get("title"))
            h_sub = cls._extract_text_obj(header.get("subtitle"))
            if h_title:
                lines.append(h_title)
            if h_sub:
                lines.append(h_sub)
        elif body.get("title"):
            top_title = cls._extract_text_obj(body.get("title"))
            if top_title:
                lines.append(top_title)

        card_body = body.get("body")
        if isinstance(card_body, dict) and isinstance(card_body.get("elements"), list):
            cls._walk_card_elements(card_body.get("elements"), lines)

        if isinstance(body.get("elements"), list):
            cls._walk_card_elements(body.get("elements"), lines)

        i18n_els = body.get("i18n_elements")
        if isinstance(i18n_els, dict):
            chosen = i18n_els.get("zh_cn")
            if not isinstance(chosen, list):
                chosen = next((v for v in i18n_els.values() if isinstance(v, list)), None)
            if isinstance(chosen, list):
                cls._walk_card_elements(chosen, lines)

        result = "\n".join(ln for ln in lines if ln).strip()
        return result or "[interactive]"

    @classmethod
    def _extract_history_text(cls, msg_type: str, raw_content: str) -> str:
        """从 im/v1/messages 返回的消息体中提取可读纯文本或占位摘要（含 Card 2.0/1.0 还原）。"""
        if msg_type == "interactive":
            try:
                body = json.loads(raw_content or "")
            except (json.JSONDecodeError, TypeError):
                return "[interactive]"
            if not isinstance(body, dict) or not body:
                return "[interactive]"
            try:
                return cls._extract_interactive_card_text(body)
            except Exception:  # noqa: BLE001
                return "[interactive]"

        try:
            body = json.loads(raw_content or "{}")
        except (json.JSONDecodeError, TypeError):
            body = {}
        if not isinstance(body, dict):
            return str(raw_content or "")
        if msg_type == "text":
            return str(body.get("text") or "").strip()
        if msg_type == "post":
            lines = []
            title = str(body.get("title") or "").strip()
            if title:
                lines.append(title)
            for para in body.get("content") or []:
                if not isinstance(para, list):
                    continue
                seg = "".join(
                    str(el.get("text") or el.get("user_name") or "")
                    for el in para
                    if isinstance(el, dict)
                ).strip()
                if seg:
                    lines.append(seg)
            return "\n".join(lines).strip()
        if msg_type == "image":
            return "[图片]"
        if msg_type == "file":
            fname = str(body.get("file_name") or "unknown").strip()
            return f"[文件: {fname}]"
        return PLACEHOLDER_MAP.get(msg_type, f"[{msg_type}]")

    def _fetch_chat_messages(
        self,
        *,
        token: str,
        chat_id: str,
        start_time: str = "",
        end_time: str = "",
        page_size: int = 50,
        max_pages: int = 10,
    ) -> tuple[list[dict], bool]:
        """调用飞书 im/v1/messages 分页拉取单个群的历史消息（按时间倒序拉取后按正序返回）。"""
        from urllib.parse import urlencode

        collected: list[dict] = []
        seen_ids: set[str] = set()
        page_token = ""
        has_more = False

        for _ in range(max_pages):
            params = {
                "container_id_type": "chat",
                "container_id": chat_id,
                "sort_type": "ByCreateTimeDesc",
                "page_size": page_size,
            }
            if start_time:
                params["start_time"] = start_time
            if end_time:
                params["end_time"] = end_time
            if page_token:
                params["page_token"] = page_token

            url = f"{FEISHU_MESSAGES_LIST_URL}?{urlencode(params)}"
            req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
            try:
                with urllib.request.urlopen(req, timeout=12) as resp:
                    body = json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as http_err:
                detail = ""
                with contextlib.suppress(Exception):
                    detail = http_err.read().decode("utf-8", errors="ignore")[:300]
                raise RuntimeError(
                    f"HTTP {http_err.code} 读取群消息失败（请确认应用已开通 im:message.group_msg 权限）：{detail}"
                ) from http_err

            if body.get("code", 0) != 0:
                raise RuntimeError(
                    f"im/v1/messages 返回错误 code={body.get('code')} msg={body.get('msg')}"
                    "（若提示无权限，请在飞书开放平台开通 im:message.group_msg）"
                )
            data = body.get("data") or {}
            for item in data.get("items") or []:
                if not isinstance(item, dict):
                    continue
                mid = str(item.get("message_id") or "").strip()
                if not mid or mid in seen_ids:
                    continue
                seen_ids.add(mid)
                msg_type = str(item.get("msg_type") or "unknown").strip()
                raw_content = str(((item.get("body") or {}).get("content")) or "")
                create_ms = str(item.get("create_time") or "").strip()
                create_iso = ""
                if create_ms.isdigit():
                    ts_val = int(create_ms) / 1000.0 if len(create_ms) >= 13 else float(int(create_ms))
                    create_iso = datetime.fromtimestamp(ts_val, timezone.utc).isoformat()
                sender = item.get("sender") or {}
                collected.append({
                    "message_id": mid,
                    "create_time": create_ms,
                    "create_time_iso": create_iso,
                    "sender_id": str(sender.get("id") or "").strip(),
                    "sender_type": str(sender.get("sender_type") or "").strip(),
                    "msg_type": msg_type,
                    "text": self._extract_history_text(msg_type, raw_content),
                    "parent_id": str(item.get("parent_id") or "").strip(),
                    "root_id": str(item.get("root_id") or "").strip(),
                })

            has_more = bool(data.get("has_more"))
            if not has_more:
                break
            page_token = str(data.get("page_token") or "").strip()
            if not page_token:
                break

        collected.reverse()
        return collected, has_more

    def _reconcile_directory_with_live(
        self, book: dict, app_id: str, live_chats: list[dict]
    ) -> dict:
        """以当前 app_id 的实时群列表为准清理旧组织残留，落盘前加锁并按 <slug> 备份旧账本。"""
        with self._directory_lock():
            try:
                latest_book = self._read_directory()
            except RecipeFailed:
                latest_book = book
            prev_app_id = str(latest_book.get("app_id") or "").strip()
            old_chats = [
                c for c in (latest_book.get("chats") or []) if isinstance(c, dict) and c.get("chat_id")
            ]
            old_senders = [
                s for s in (latest_book.get("senders") or []) if isinstance(s, dict) and s.get("sender_id")
            ]

            live_by_id = {c["chat_id"]: c for c in live_chats}
            same_app = bool(prev_app_id and prev_app_id == app_id)

            merged_chats: dict[str, dict] = {cid: dict(c) for cid, c in live_by_id.items()}
            pruned_count = 0

            if same_app:
                # 同一个 app_id：保留已记录的 1v1 p2p 会话；已退群/不存在的旧群从名录移除
                for c in old_chats:
                    cid = str(c["chat_id"]).strip()
                    ctype = str(c.get("chat_type") or "group").strip()
                    if ctype == "p2p":
                        merged_chats[cid] = dict(c)
                    elif cid not in live_by_id:
                        pruned_count += 1
                valid_cids = set(merged_chats.keys())
                kept_senders: list[dict] = []
                for s in old_senders:
                    s_copy = dict(s)
                    cids = [x for x in (s_copy.get("chat_ids") or []) if x in valid_cids]
                    if cids:
                        s_copy["chat_ids"] = sorted(set(cids))
                        kept_senders.append(s_copy)
            else:
                # 切换了 app_id 或历史无 app_id 标记的旧账本：旧组织残留全部清理，仅保留当前 app_id 实时群
                pruned_count = sum(1 for c in old_chats if str(c["chat_id"]).strip() not in live_by_id)
                kept_senders = []

            backup_file = ""
            if (not same_app or pruned_count > 0) and (old_chats or old_senders):
                ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
                backup_file = self._legacy_directory_filename(ts)
                try:
                    self.store.write_json(latest_book, backup_file)
                except (RecipeFailed, OSError) as err:
                    self.warn(f"旧名录备份失败（{err}），仍继续写入新名录")
                    backup_file = ""

            payload = {
                "app_id": app_id,
                "synced_at": datetime.now(timezone.utc).isoformat(),
                "chats": sorted(merged_chats.values(), key=lambda c: c.get("name") or c["chat_id"]),
                "senders": sorted(kept_senders, key=lambda s: s["sender_id"]),
            }
            try:
                self.store.write_json(payload, self._directory_filename())
            except (RecipeFailed, OSError) as err:
                self.warn(f"名录写不动：{err}")

            return {
                "chats": payload["chats"],
                "senders": payload["senders"],
                "pruned_legacy_count": pruned_count,
                "backup_file": backup_file,
            }

    def _fetch_bot_open_id(self, app_id: str, app_secret: str) -> str:
        try:
            req = urllib.request.Request(
                FEISHU_TOKEN_URL,
                data=json.dumps({"app_id": app_id, "app_secret": app_secret}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
            )
            with urllib.request.urlopen(req, timeout=10) as resp:
                token = json.loads(resp.read().decode("utf-8")).get("tenant_access_token")
            if not token:
                raise self.fail("飞书没有发回 tenant_access_token，请检查 app_id/app_secret 是否对得上")
            req2 = urllib.request.Request(
                FEISHU_BOT_INFO_URL, headers={"Authorization": f"Bearer {token}"}
            )
            with urllib.request.urlopen(req2, timeout=10) as resp2:
                info = json.loads(resp2.read().decode("utf-8"))
            open_id = ((info.get("bot") or {}).get("open_id") or "").strip()
        except RecipeFailed:
            raise
        except (urllib.error.URLError, OSError, TimeoutError,
                json.JSONDecodeError, AttributeError, ValueError) as err:
            raise self.fail(f"取不到机器人自己的 open_id：{err}") from err
        if not open_id:
            raise self.fail("飞书返回的 bot 信息里没有 open_id，长连接不起——判不了「@ 了我」")
        return open_id

    def _load_console_policy(self) -> tuple[dict, dict]:
        """读取 feishu_console 策略；总线上不可达时按默认 1v1 放行策略降级。"""
        policy = dict(DEFAULT_P2P_POLICY)
        bindings: dict = {}
        try:
            res = self.ask("feishu_console", "status", timeout=5)
            cfg = res.get("config") if isinstance(res, dict) else None
            if isinstance(cfg, dict):
                p2p = cfg.get("p2p_policy")
                if isinstance(p2p, dict):
                    policy.update({
                        "enabled": bool(p2p.get("enabled", True)),
                        "require_keyword": bool(p2p.get("require_keyword", False)),
                        "whitelist_mode": str(p2p.get("whitelist_mode") or "open").strip() or "open",
                        "whitelist_open_ids": [
                            str(x).strip() for x in (p2p.get("whitelist_open_ids") or []) if str(x).strip()
                        ],
                    })
                cb = cfg.get("chat_bindings")
                if isinstance(cb, dict):
                    bindings = cb
        except Exception as err:  # noqa: BLE001
            self.warn(f"读取 feishu_console 策略失败，使用默认 p2p 策略：{err}")

        if "p2p_require_keyword" in self.params:
            policy["require_keyword"] = bool(self.params["p2p_require_keyword"])
        return policy, bindings

    def _build_api_client(self, app_id: str, app_secret: str):
        import lark_oapi as lark
        return (
            lark.Client.builder()
            .app_id(app_id)
            .app_secret(app_secret)
            .domain(lark.FEISHU_DOMAIN)
            .log_level(lark.LogLevel.WARNING)
            .timeout(10)
            .build()
        )

    # ── 名录 ───────────────────────────────────────────────────────────────

    def _profile_slug(self) -> str:
        raw = str(self.params.get("secret_profile") or "").strip()
        return re.sub(r"[^a-zA-Z0-9_-]+", "_", raw) if raw else ""

    def _directory_filename(self) -> str:
        slug = self._profile_slug()
        return f"directory.{slug}.json" if slug else "directory.json"

    def _legacy_directory_filename(self, ts: str) -> str:
        slug = self._profile_slug() or "default"
        return f"directory.legacy.{slug}.{ts}.json"

    @contextlib.contextmanager
    def _directory_lock(self):
        """名录读写互斥：进程内线程锁 + 基类跨进程文件锁 self.lock("directory")。"""
        with _DIRECTORY_THREAD_LOCK, self.lock("directory", stale_after=30):
            yield

    def _snapshot_filename(self) -> str:
        slug = self._profile_slug()
        return f"group_messages_latest.{slug}.json" if slug else "group_messages_latest.json"

    def _read_directory(self) -> dict:
        fname = self._directory_filename()
        book = self.store.read_json(fname, default=None)
        if book is None:
            return {"chats": [], "senders": []}
        if not isinstance(book, dict):
            raise self.fail(f"{fname} 里不是一个对象，本模块不覆盖重建，请人来看一眼")
        return book

    def _record(
        self,
        chat_id: str,
        chat_name: str,
        sender_id: str,
        last_seen,
        chat_type: str = "group",
        open_id: str = "",
    ) -> None:
        """加锁把观察到的一个会话（群聊或 p2p 私聊）+ 一个人合并进 directory.json。"""
        try:
            with self._directory_lock():
                try:
                    book = self._read_directory()
                except RecipeFailed as err:
                    self.warn(f"名录读不动（{err}），本条不记，原文保持不动")
                    return

                app_id, _ = self._peek_credentials()
                prev_app_id = str(book.get("app_id") or "").strip()
                if app_id and prev_app_id and prev_app_id != app_id:
                    # 检测到应用切换，先按 <slug> 备份旧账本再从空账本记录新组织会话
                    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
                    with contextlib.suppress(RecipeFailed, OSError):
                        self.store.write_json(book, self._legacy_directory_filename(ts))
                    book = {"app_id": app_id, "chats": [], "senders": []}

                chats: dict[str, dict] = {}
                for c in book.get("chats") or []:
                    if isinstance(c, dict) and c.get("chat_id"):
                        cid = c["chat_id"]
                        entry = {"chat_id": cid, "name": c.get("name") or cid}
                        if c.get("chat_type"):
                            entry["chat_type"] = c["chat_type"]
                        if c.get("open_id"):
                            entry["open_id"] = c["open_id"]
                        chats[cid] = entry

                if chat_id:
                    prev = chats.get(chat_id, {})
                    entry = {
                        "chat_id": chat_id,
                        "name": chat_name or prev.get("name") or chat_id,
                        "chat_type": chat_type or prev.get("chat_type") or "group",
                    }
                    resolved_oid = open_id or prev.get("open_id") or ""
                    if resolved_oid:
                        entry["open_id"] = resolved_oid
                    chats[chat_id] = entry

                senders = {}
                for s in book.get("senders") or []:
                    if isinstance(s, dict) and s.get("sender_id"):
                        senders[s["sender_id"]] = dict(s)
                if sender_id:
                    cur = senders.get(sender_id)
                    if cur:
                        ids = set(cur.get("chat_ids") or [])
                        if chat_id:
                            ids.add(chat_id)
                        cur["chat_ids"] = sorted(ids)
                        cur["last_seen"] = last_seen
                    else:
                        senders[sender_id] = {
                            "sender_id": sender_id,
                            "chat_ids": [chat_id] if chat_id else [],
                            "last_seen": last_seen,
                        }

                payload = {
                    "app_id": app_id or prev_app_id,
                    "chats": sorted(chats.values(), key=lambda c: c.get("name") or c["chat_id"]),
                    "senders": [senders[k] for k in sorted(senders)],
                }
                try:
                    self.store.write_json(payload, self._directory_filename())
                except (RecipeFailed, OSError) as err:
                    self.warn(f"名录写不动：{err}")
        except RecipeFailed as err:
            self.warn(f"名录加锁失败（{err}），本条暂不记名录")

    # ── 附件 ───────────────────────────────────────────────────────────────

    @staticmethod
    def _safe_name(raw, fallback: str) -> str:
        name = str(raw or "").replace("\\", "/")
        name = os.path.basename(name).replace("\x00", "").strip()
        if name in ("", ".", ".."):
            return fallback
        return name[:180]

    def _attachment_path(self, *parts: str):
        try:
            p = self.store.path(*parts)
        except RecipeFailed as err:
            self.warn(f"附件路径越出落点，丢掉这个附件：{err}")
            return None
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
        except OSError as err:
            self.warn(f"附件目录建不出来：{err}")
            return None
        return p

    def _download_image(self, image_key: str, message_id: str):
        from lark_oapi.api.im.v1 import GetImageRequest, GetMessageResourceRequest

        cached = self._attachment_path("attachments", "images",
                                       f"{self._safe_name(image_key, 'image')}.png")
        if cached is None:
            return None
        if cached.exists():
            return str(cached)
        try:
            if message_id:
                req = (GetMessageResourceRequest.builder()
                       .message_id(message_id).file_key(image_key).type("image").build())
                resp = self._api.im.v1.message_resource.get(req)
                if resp.success() and resp.file:
                    cached.write_bytes(resp.file.read())
                    return str(cached)
            req = GetImageRequest.builder().image_key(image_key).build()
            resp = self._api.im.v1.image.get(req)
            if resp.success() and resp.file:
                cached.write_bytes(resp.file.read())
                return str(cached)
            self.warn(f"图片下不动 {image_key}：code={resp.code} msg={resp.msg}")
        except Exception as err:  # noqa: BLE001
            self.warn(f"图片下不动 {image_key}：{err}")
        return None

    def _download_file(self, file_key: str, file_name: str, message_id: str):
        from lark_oapi.api.im.v1 import GetMessageResourceRequest

        safe = self._safe_name(file_name, "unknown")
        cached = self._attachment_path("attachments", "files",
                                       f"{self._safe_name(file_key, 'file')}_{safe}")
        if cached is None:
            return None
        if cached.exists():
            return str(cached)
        try:
            req = (GetMessageResourceRequest.builder()
                   .message_id(message_id).file_key(file_key).type("file").build())
            resp = self._api.im.v1.message_resource.get(req)
            if resp.success() and resp.file:
                cached.write_bytes(resp.file.read())
                return str(cached)
            self.warn(f"文件下不动 {safe}：code={resp.code} msg={resp.msg}")
        except Exception as err:  # noqa: BLE001
            self.warn(f"文件下不动 {safe}：{err}")
        return None

    # ── 正文 ───────────────────────────────────────────────────────────────

    @classmethod
    def _extract_text_only(cls, msg_type: str, content_str: str) -> str:
        """纯文本提取（绝不下载图片/文件附件），用于 J3 关键词前置门禁。"""
        try:
            content = json.loads(content_str)
        except (json.JSONDecodeError, TypeError):
            return str(content_str or "")
        if not isinstance(content, dict):
            return ""
        if msg_type == "text":
            return content.get("text", "") or ""
        if msg_type == "post":
            title = content.get("title", "")
            text_parts = [title] if title else []
            for lang_content in content.values():
                if not isinstance(lang_content, list):
                    continue
                for para in lang_content:
                    if not isinstance(para, list):
                        continue
                    for elem in para:
                        if isinstance(elem, dict) and elem.get("tag") == "text":
                            text_parts.append(elem.get("text", "") or "")
            return "\n".join(text_parts)
        if msg_type == "interactive":
            extracted = cls._extract_history_text("interactive", content_str)
            return extracted if extracted != "[interactive]" else ""
        return ""

    def _extract(self, msg_type: str, content_str: str, message_id: str) -> tuple:
        try:
            content = json.loads(content_str)
        except (json.JSONDecodeError, TypeError):
            return str(content_str or ""), "", []
        if not isinstance(content, dict):
            return "", PLACEHOLDER_MAP.get(msg_type, f"[{msg_type}]"), []

        paths = []
        if msg_type == "text":
            return content.get("text", "") or "", "", paths

        if msg_type == "post":
            title = content.get("title", "")
            text_parts = [title] if title else []
            ph_parts = []
            for lang_content in content.values():
                if not isinstance(lang_content, list):
                    continue
                for para in lang_content:
                    if not isinstance(para, list):
                        continue
                    for elem in para:
                        if not isinstance(elem, dict):
                            continue
                        if elem.get("tag") == "text":
                            text_parts.append(elem.get("text", "") or "")
                        elif elem.get("tag") == "img" and elem.get("image_key"):
                            p = self._download_image(elem["image_key"], message_id)
                            if p:
                                paths.append(p)
                                ph_parts.append(f"[图片: {p}]")
            return "\n".join(text_parts), "\n".join(ph_parts), paths

        if msg_type == "image":
            image_key = content.get("image_key", "")
            if image_key:
                p = self._download_image(image_key, message_id)
                if p:
                    paths.append(p)
                    return "", f"[图片: {p}]", paths
            return "", "[图片]", paths

        if msg_type == "file":
            file_name = content.get("file_name", "unknown")
            file_key = content.get("file_key", "")
            if file_key and message_id:
                p = self._download_file(file_key, file_name, message_id)
                if p:
                    paths.append(p)
                    return "", f"[文件: {p}]", paths
            return "", f"[文件: {self._safe_name(file_name, 'unknown')}]", paths

        if msg_type == "interactive":
            extracted = self._extract_history_text("interactive", content_str)
            return (extracted, "", paths) if extracted != "[interactive]" else ("", "[interactive]", paths)

        return "", PLACEHOLDER_MAP.get(msg_type, f"[{msg_type}]"), paths

    def _quoted_text(self, message_id: str):
        from lark_oapi.api.im.v1 import GetMessageRequest
        try:
            req = GetMessageRequest.builder().message_id(message_id).build()
            resp = self._api.im.v1.message.get(req)
            if not resp.success() or not resp.data or not resp.data.items:
                self.warn(f"取不回被引用的消息 {message_id}：{getattr(resp, 'msg', '')}")
                return None
            msg = resp.data.items[0]
            body, ph, _ = self._extract(msg.msg_type, msg.body.content if msg.body else "{}",
                                        message_id)
            combined = "\n".join(p for p in (body, ph) if p).strip()
            return combined or None
        except Exception as err:  # noqa: BLE001
            self.warn(f"取不回被引用的消息 {message_id}：{err}")
            return None

    def _react(self, message_id: str, emoji_type: str = "OK") -> None:
        from lark_oapi.api.im.v1 import (
            CreateMessageReactionRequest,
            CreateMessageReactionRequestBody,
            Emoji,
        )
        try:
            body = (CreateMessageReactionRequestBody.builder()
                    .reaction_type(Emoji.builder().emoji_type(emoji_type).build()).build())
            req = (CreateMessageReactionRequest.builder()
                   .message_id(message_id).request_body(body).build())
            resp = self._api.im.v1.message_reaction.create(req)
            if not resp.success():
                self.warn(f"表情回执没打上 {message_id}：{resp.msg}")
        except Exception as err:  # noqa: BLE001
            self.warn(f"表情回执没打上 {message_id}：{err}")

    def _chat_name(self, chat_id: str) -> str:
        if not chat_id:
            return ""
        cache = getattr(self, "_chat_name_cache", None)
        if cache is None:
            cache = {}
            self._chat_name_cache = cache
        ttl = float(getattr(self, "_chat_name_cache_ttl", 300.0))
        now = time.monotonic()
        hit = cache.get(chat_id)
        if hit is not None and (now - hit[0]) < ttl:
            return hit[1]
        try:
            from lark_oapi.api.im.v1 import GetChatRequest
            req = GetChatRequest.builder().chat_id(chat_id).build()
            resp = self._api.im.v1.chat.get(req)
            if resp.success() and resp.data:
                name = resp.data.name or chat_id
                if len(cache) >= 512:
                    expired = [k for k, (ts, _) in cache.items() if (now - ts) >= ttl]
                    for k in expired:
                        cache.pop(k, None)
                    if len(cache) >= 512:
                        cache.clear()
                cache[chat_id] = (now, name)
                return name
        except Exception as err:  # noqa: BLE001
            self.warn(f"取不到群名 {chat_id}：{err}")
        return chat_id

    def _cache_user_name(self, open_id: str, name: str, *, now: float | None = None) -> None:
        oid = _safe_str(open_id)
        clean = _safe_str(name)
        if not oid or not clean or _is_raw_operator_id(clean):
            return
        cache = getattr(self, "_user_name_cache", None)
        if cache is None:
            cache = {}
            self._user_name_cache = cache
        ts = time.monotonic() if now is None else now
        if len(cache) >= 2048:
            cache.clear()
        cache[oid] = (ts, clean)

    def _resolve_user_name(self, open_id: str, *, chat_id: str = "") -> str:
        """按 内存缓存 -> 群/会话成员列表 -> 通讯录用户接口 顺序解析飞书成员真实姓名（非致命，负缓存防抖）。"""
        oid = _safe_str(open_id)
        if not oid:
            return ""
        cache = getattr(self, "_user_name_cache", None)
        if cache is None:
            cache = {}
            self._user_name_cache = cache
        now = time.monotonic()
        hit = cache.get(oid)
        if hit is not None:
            ts, cached_name = hit
            ttl = float(
                getattr(
                    self,
                    "_user_name_cache_ttl" if cached_name else "_user_name_miss_ttl",
                    600.0 if cached_name else 300.0,
                )
            )
            if (now - ts) < ttl:
                return cached_name

        api = getattr(self, "_api", None)
        if api is None:
            return ""

        # 1) 优先拉取当前会话成员（机器人进群/私聊天然具备 im:chat 权限，一次缓存整群姓名）
        clean_chat = _safe_str(chat_id)
        if clean_chat:
            try:
                from lark_oapi.api.im.v1 import GetChatMembersRequest

                req = (
                    GetChatMembersRequest.builder()
                    .chat_id(clean_chat)
                    .member_id_type("open_id")
                    .page_size(100)
                    .build()
                )
                resp = api.im.v1.chat_members.get(req)
                if resp.success() and resp.data and getattr(resp.data, "items", None):
                    for member in resp.data.items:
                        mid = _safe_str(getattr(member, "member_id", ""))
                        mname = _safe_str(getattr(member, "name", ""))
                        if mid and mname:
                            self._cache_user_name(mid, mname, now=now)
                    found = cache.get(oid)
                    if found is not None and found[1]:
                        return found[1]
            except Exception:  # noqa: BLE001
                pass

        # 2) 回落通讯录单用户查询（具备 contact:user.base:readonly 权限时生效）
        try:
            from lark_oapi.api.contact.v3 import GetUserRequest

            req = (
                GetUserRequest.builder()
                .user_id(oid)
                .user_id_type("open_id")
                .build()
            )
            resp = api.contact.v3.user.get(req)
            user_obj = getattr(resp.data, "user", None) if resp.success() and resp.data else None
            uname = _safe_str(getattr(user_obj, "name", "") if user_obj else "")
            if uname and not _is_raw_operator_id(uname):
                self._cache_user_name(oid, uname, now=now)
                return uname
        except Exception:  # noqa: BLE001
            pass

        cache[oid] = (now, "")
        return ""

    @staticmethod
    def _mentions_of(msg) -> list:
        out = []
        for m in (getattr(msg, "mentions", None) or []):
            mid = getattr(m, "id", None)
            out.append({
                "key": getattr(m, "key", None),
                "id": {
                    "open_id": getattr(mid, "open_id", None),
                    "union_id": getattr(mid, "union_id", None),
                    "user_id": getattr(mid, "user_id", None),
                } if mid is not None else {},
                "name": getattr(m, "name", None),
            })
        return out

    def _bot_mentioned(self, mentions: list) -> bool:
        if not (mentions and self._bot_open_id):
            return False
        for m in mentions:
            if not isinstance(m, dict):
                continue
            mid = m.get("id", {})
            if isinstance(mid, dict):
                if _safe_str(mid.get("open_id")) == self._bot_open_id:
                    return True
            elif _safe_str(mid) == self._bot_open_id:
                return True
        return False

    @staticmethod
    def _is_valid_explicit_mention(mention: object) -> bool:
        """判断单条飞书 mention 是否构成有效显式提及（含 @其他机器人、@成员、@所有人）。"""
        if not isinstance(mention, dict):
            return False
        if _safe_str(mention.get("key")) == "@_all":
            return True
        mid = mention.get("id")
        if isinstance(mid, dict):
            return any(_safe_str(mid.get(field)) for field in ("open_id", "user_id", "union_id"))
        return bool(_safe_str(mid))

    def _has_other_explicit_mention(self, mentions: list) -> bool:
        """检查是否存在指向非本机器人的有效显式提及（不含空占位对象）。"""
        if not mentions:
            return False
        for m in mentions:
            if not self._is_valid_explicit_mention(m):
                continue
            mid = m.get("id")
            open_id = _safe_str(mid.get("open_id")) if isinstance(mid, dict) else _safe_str(mid)
            if self._bot_open_id and open_id == self._bot_open_id:
                continue
            return True
        return False

    def _strip_mentions(self, text: str, mentions: list) -> str:
        for m in (mentions or []):
            key = m.get("key")
            if not key:
                continue
            mid = m.get("id", {})
            open_id = mid.get("open_id") if isinstance(mid, dict) else mid
            if self._bot_open_id and open_id == self._bot_open_id:
                text = text.replace(key, "")
            else:
                name = m.get("name") or ""
                if name:
                    text = text.replace(key, f"@{name}")
        text = re.sub(r"@frago\s*", "", text, flags=re.IGNORECASE)
        return text.strip()

    # ── 卡片交互回调 ──────────────────────────────────────────────────────

    def _on_card_action(self, event):
        """飞书 card.action.trigger 同步入口（必须 3 秒内返回 P2CardActionTriggerResponse）。"""
        try:
            return self._handle_card_action(event)
        except Exception as err:  # noqa: BLE001
            self.warn(f"卡片回调处理异常：{err}")
            return _build_card_trigger_response(
                "warning",
                "卡片回调处理失败，请稍后重试或直接回复文字",
            )

    def _handle_card_action(self, event):
        payload = build_card_action_event(
            event,
            secret_profile=str(self.params.get("secret_profile") or "").strip(),
        )
        op_dict = payload.get("operator") if isinstance(payload.get("operator"), dict) else {}
        ctx_dict = payload.get("context") if isinstance(payload.get("context"), dict) else {}
        op_oid = _safe_str(op_dict.get("open_id"))
        if op_oid and not _safe_str(op_dict.get("display_name")):
            resolved_name = self._resolve_user_name(
                op_oid, chat_id=_safe_str(ctx_dict.get("open_chat_id"))
            )
            if resolved_name:
                op_dict["display_name"] = resolved_name
        try:
            body = self.bus._call("/api/bus/card-action", payload, timeout=2.3)
        except BusUnavailable as err:
            msg = str(err)
            cause = getattr(err, "__cause__", None)
            reason = getattr(cause, "reason", None)
            if (
                isinstance(cause, (TimeoutError, socket.timeout))
                or isinstance(reason, (TimeoutError, socket.timeout))
                or "timed out" in msg.lower()
            ):
                return _build_card_trigger_response(
                    "warning",
                    "Frago 服务响应超时，请稍后重试或直接回复文字",
                )
            if "未设置" in msg:
                return _build_card_trigger_response(
                    "warning",
                    "底座卡片回调接口(G2)尚未就绪，请直接回复文字",
                )
            return _build_card_trigger_response(
                "warning",
                "底座卡片回调接口(G2)暂不可达，请直接回复文字",
            )
        except RecipeFailed as err:
            msg = str(err)
            if any(code in msg for code in ("总线返回 404", "总线返回 405", "总线返回 501")):
                return _build_card_trigger_response(
                    "warning",
                    "底座卡片回调接口(G2)尚未就绪，请直接回复文字",
                )
            return _build_card_trigger_response(
                "error",
                f"卡片提交失败（{msg}），请稍后重试",
            )
        except (OSError, json.JSONDecodeError, ValueError):
            return _build_card_trigger_response(
                "warning",
                "卡片回调响应解析异常，请直接回复文字",
            )

        toast = body.get("toast") if isinstance(body, dict) else None
        toast_type = (toast.get("type") if isinstance(toast, dict) else None) or ("success" if body.get("ok") else "warning")
        toast_content = (toast.get("content") if isinstance(toast, dict) else None) or (
            "已提交决策" if body.get("ok") else "该决策卡暂不可用"
        )
        status = str(body.get("status") or "").strip().lower()
        card_override = body.get("card_override") if isinstance(body, dict) else None
        updated_card = body.get("updated_card") if isinstance(body, dict) else None
        if status == "pending":
            if isinstance(card_override, dict) and card_override:
                return _build_card_trigger_response(toast_type, toast_content, card_override)
            if isinstance(updated_card, dict) and updated_card:
                return _build_card_trigger_response(toast_type, toast_content, updated_card)
            return _build_card_trigger_response(toast_type, toast_content)

        backend_frozen = body.get("frozen_card") if isinstance(body, dict) else None
        if status == "auto_selected" and isinstance(card_override, dict) and card_override:
            return _build_card_trigger_response(toast_type, toast_content, card_override)
        if isinstance(backend_frozen, dict) and backend_frozen:
            return _build_card_trigger_response(toast_type, toast_content, backend_frozen)
        if isinstance(card_override, dict) and card_override:
            return _build_card_trigger_response(toast_type, toast_content, card_override)

        if status in ("answered", "auto_selected", "superseded", "rejected", "expired") or body.get("ok"):
            frozen = build_frozen_card(body.get("resolved_summary"), status=status or "answered")
            return _build_card_trigger_response(toast_type, toast_content, frozen)
        return _build_card_trigger_response(toast_type, toast_content)

    # ── 事件 ───────────────────────────────────────────────────────────────

    def _on_message(self, event) -> None:
        try:
            self._handle(event)
        except Exception as err:  # noqa: BLE001
            self.warn(f"这条消息处理不了，跳过：{err}")

    def _group_allowed(self, chat_id: str) -> bool:
        binding = self._chat_bindings.get(chat_id) if chat_id else None
        return not (isinstance(binding, dict) and binding.get("whitelisted") is False)

    def _p2p_allowed(self, chat_id: str, sender_id: str) -> bool:  # noqa: ARG002
        if not self._p2p_policy.get("enabled", True):
            return False
        wl_mode = self._p2p_policy.get("whitelist_mode", "open")
        if wl_mode == "whitelist_only":
            allowed_ids = set(self._p2p_policy.get("whitelist_open_ids") or [])
            return bool(sender_id and sender_id in allowed_ids)
        return True

    def _needs_keyword(self, chat_type: str, chat_id: str, sender_id: str) -> bool:
        if chat_type != "p2p":
            return True
        if "p2p_require_keyword" in self.params:
            return bool(self.params["p2p_require_keyword"])
        for key in (sender_id, chat_id):
            if key and isinstance(self._chat_bindings.get(key), dict):
                b = self._chat_bindings[key]
                if "require_keyword" in b:
                    return bool(b["require_keyword"])
        return bool(self._p2p_policy.get("require_keyword", False))

    def _handle(self, event) -> None:
        ev = event.event
        msg = ev.message
        sender = ev.sender

        msg_id = msg.message_id
        chat_id = msg.chat_id
        chat_type = (getattr(msg, "chat_type", "") or "").strip() or "group"
        create_time = msg.create_time
        msg_type = msg.message_type
        self.log(f"收到 msg_id={msg_id} chat={chat_id} chat_type={chat_type} type={msg_type}")

        sender_id = ""
        if sender and getattr(sender, "sender_id", None):
            sender_id = getattr(sender.sender_id, "open_id", "") or ""
        sender_type = getattr(sender, "sender_type", "") if sender else ""

        # J1｜不是机器人自己发的。丢弃，且不记名录。
        if sender_type == "app":
            return

        # J2｜群聊与 p2p 私聊门禁均统一读取 feishu_console 策略（不再读 config.json）。
        if chat_type == "p2p":
            if not self._p2p_allowed(chat_id, sender_id):
                return
        else:
            if not self._group_allowed(chat_id):
                return

        # ——— 走到这里就记名录 ———
        chat_name = self._chat_name(chat_id) if chat_id else ""
        if chat_type == "p2p" and (not chat_name or chat_name == chat_id):
            chat_name = f"私聊:{sender_id[-6:]}" if sender_id else chat_id
        self._record(
            chat_id,
            chat_name,
            sender_id,
            create_time,
            chat_type=chat_type,
            open_id=sender_id if chat_type == "p2p" else "",
        )

        mentions = self._mentions_of(msg)
        for m in mentions:
            if isinstance(m, dict):
                mid = m.get("id")
                m_oid = _safe_str(mid.get("open_id")) if isinstance(mid, dict) else ""
                m_name = _safe_str(m.get("name"))
                if m_oid and m_name:
                    self._cache_user_name(m_oid, m_name)
        needs_keyword = self._needs_keyword(chat_type, chat_id, sender_id)
        bot_mentioned = self._bot_mentioned(mentions)

        # J3（P2 前置排他拦截）｜群聊显式 @ 了非本机器人（含 @其他机器人、@群成员、@所有人）
        # 且未 @ 本通道时，严格拦截，放弃 frago 关键词唤醒，不下载附件、不投递、不打表情（#175）。
        if (
            needs_keyword
            and chat_type != "p2p"
            and not bot_mentioned
            and self._has_other_explicit_mention(mentions)
        ):
            self.log(
                f"{msg_id} 显式 @ 非本机器人（未命中本通道 {self._bot_open_id}），"
                "放弃 frago 关键词唤醒，不投递、不打表情"
            )
            return

        # J3（P1/P3/P4 前置门禁）｜先纯文本提取判定关键词，未命中绝不调用 _extract 下载附件（B4）。
        probe_text = self._extract_text_only(msg_type, msg.content or "{}")
        frago_keyword_hit = bool(probe_text and re.search(r"frago", probe_text, re.IGNORECASE))
        bare_frago_mention = bool(probe_text and re.search(r"@frago", probe_text, re.IGNORECASE))
        if needs_keyword and not (bot_mentioned or frago_keyword_hit):
            self.log(f"没 @ 也没提 frago，{msg_id} 只当上下文，不投递、不下载附件")
            return

        # J5｜system 消息直接跳过，避免触发无谓附件下载。
        if msg_type == "system":
            return

        # 正文和附件（仅通过门禁后才下载图片/文件附件）。
        body_text, placeholder, attachments = self._extract(
            msg_type, msg.content or "{}", msg_id
        )

        if "This message was recalled" in body_text or "This message was recalled" in placeholder:
            return
        clean_body = self._strip_mentions(body_text, mentions) if body_text else ""
        prompt = "\n".join(p for p in (clean_body, placeholder) if p).strip()

        # P3｜引用回复：先尝试取回被引用原文，避免「仅引用 + @机器人」被误判为空消息。
        parent_id = getattr(msg, "parent_id", None) or None
        quoted = self._quoted_text(parent_id) if parent_id else None

        bare_mention = False
        if not prompt:
            if bot_mentioned or bare_frago_mention:
                bare_mention = True
                prompt = "（用户仅 @ 了你，未附带新正文，请结合本群最近上下文理解前文讨论并回复）"
            elif quoted:
                prompt = f"<quoted_message>{quoted}</quoted_message>"
                quoted = None
            else:
                return

        if quoted:
            prompt = f"<quoted_message>{quoted}</quoted_message>\n{prompt}"

        event_id = _safe_str(getattr(getattr(event, "header", None), "event_id", None))
        root_id = _safe_str(getattr(msg, "root_id", None))
        thread_id = _safe_str(getattr(msg, "thread_id", None))

        reply_context = {
            "chat_id": chat_id,
            "chat_name": chat_name,
            "chat_type": chat_type,
            "message_id": msg_id,
            "parent_message_id": parent_id,
            "sender_id": sender_id,
            "create_time": _safe_str(create_time),
            "event_id": event_id,
            "msg_type": _safe_str(msg_type),
            "root_id": root_id,
            "thread_id": thread_id,
        }
        profile_name = str(self.params.get("secret_profile") or "").strip()
        if profile_name:
            reply_context["secret_profile"] = profile_name
        if bare_mention:
            reply_context["bare_mention"] = True
        if chat_type == "p2p" and sender_id:
            reply_context["open_id"] = sender_id
        if sender_id:
            sender_name = self._resolve_user_name(sender_id, chat_id=chat_id)
            if sender_name:
                reply_context["sender_name"] = sender_name
        if attachments:
            reply_context["attachments"] = attachments

        self._send({
            "type": "message",
            "id": msg_id,
            "prompt": prompt,
            "reply_context": reply_context,
        })

        # A1｜投递成功后打个表情。
        self._react(msg_id)


FeishuStreamMessages.main()
