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

import json
import os
import re
import socket
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from frago_recipe import BusUnavailable, Recipe, RecipeFailed, export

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

#: 白名单读平台的配置，只读不写。
FRAGO_CONFIG_PATH = Path.home() / ".frago" / "config.json"

#: 飞书开放平台（取 bot open_id 走 urllib，在 stdout 改道之前）。
FEISHU_TOKEN_URL = "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal"
FEISHU_BOT_INFO_URL = "https://open.feishu.cn/open-apis/bot/v3/info"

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


def build_card_action_event(event) -> dict:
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

    if raw_value.get("suggestion_text") is not None:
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
        "correlation_id": correlation_id,
        "operator": {
            "open_id": _safe_str(getattr(operator, "open_id", "")),
            "user_id": _safe_str(getattr(operator, "user_id", "")),
        },
        "context": {
            "open_message_id": _safe_str(getattr(context, "open_message_id", "")),
            "open_chat_id": _safe_str(getattr(context, "open_chat_id", "")),
        },
        "submission": {
            "action_kind": action_kind,
            "selected_keys": selected_keys,
            "text": text,
            "raw_form_value": raw_form,
        },
        "triggered_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }


def build_frozen_card(resolved_summary: dict | None, status: str = "answered") -> dict:
    """构建冻结态只读 Card 2.0（移除全部可点击交互组件）。"""
    summary = resolved_summary if isinstance(resolved_summary, dict) else {}
    answer_text = _safe_str(summary.get("answer_text"))
    answered_by = _safe_str(summary.get("answered_by"))
    answered_at = _safe_str(summary.get("answered_at"))

    if status == "answered":
        title = "已提交决策"
        template = "green"
    elif status == "superseded":
        title = "已在对话/WebUI 中处理"
        template = "grey"
    else:
        title = "决策卡已失效"
        template = "grey"

    lines = []
    if answer_text:
        lines.append(answer_text)
    meta = [x for x in (f"操作人：{answered_by}" if answered_by else "",
                        f"时间：{answered_at}" if answered_at else "") if x]
    if meta:
        lines.append(" · ".join(meta))
    if not lines:
        lines.append(f"当前状态：{status}")

    return {
        "schema": "2.0",
        "config": {"update_multi": True},
        "header": {
            "title": {"tag": "plain_text", "content": title},
            "template": template,
        },
        "body": {
            "elements": [
                {"tag": "markdown", "content": "\n\n".join(lines)},
            ]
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


class FeishuStreamMessages(Recipe):
    """飞书长连接消息流：命中的消息一行 JSON 打到真 stdout，进程常驻。"""

    name = "feishu_stream_messages"
    version = "2.0.0"

    default_mode = "stream"

    #: 只读读取控制台策略（底座未就绪或控制台未运行时自动降级默认策略）。
    imports = {
        "feishu_console": ("status",),
    }

    def __init__(self, params: dict | None = None):
        super().__init__(params)
        self._wire = None
        self._bot_open_id = ""
        self._allowed_chats: set = set()
        self._allowed_senders: set = set()
        self._p2p_policy: dict = dict(DEFAULT_P2P_POLICY)
        self._chat_bindings: dict = {}
        self._api = None

    # ── stream ─────────────────────────────────────────────────────────────

    def mode_stream(self) -> dict:
        """订阅 im.message.receive_v1 与 card.action.trigger，进程常驻。"""
        landing = self.data_dir

        app_id, app_secret = self._load_credentials()
        self._bot_open_id = self._fetch_bot_open_id(app_id, app_secret)

        self._open_wire()
        self.log(f"落点 {landing}")
        self.log(f"bot_open_id={self._bot_open_id}")

        self._allowed_chats, self._allowed_senders = self._load_whitelist()
        self._p2p_policy, self._chat_bindings = self._load_console_policy()
        self.log(
            f"白名单 群={len(self._allowed_chats) or 'ALL'} "
            f"人={len(self._allowed_senders) or 'ALL'} "
            f"p2p_enabled={self._p2p_policy.get('enabled')} "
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
        dispatcher = builder.build()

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
        """机器人见过的所有群、私聊会话和人。只读落点里的 directory.json，不触网。"""
        book = self._read_directory()
        chats = book.get("chats") or []
        senders = book.get("senders") or []
        return {
            "chats": chats,
            "senders": senders,
            "chat_count": len(chats),
            "sender_count": len(senders),
        }

    # ── stdout 这条道 ──────────────────────────────────────────────────────

    def _open_wire(self) -> None:
        self._wire = sys.stdout
        sys.stdout = sys.stderr

    def _send(self, payload: dict) -> None:
        self._wire.write(json.dumps(payload, ensure_ascii=False) + "\n")
        self._wire.flush()

    # ── 前置 ───────────────────────────────────────────────────────────────

    def _load_credentials(self) -> tuple:
        raw = (os.environ.get("FRAGO_SECRETS") or "").strip() or "{}"
        try:
            secrets = json.loads(raw)
        except json.JSONDecodeError:
            secrets = {}
        if not isinstance(secrets, dict):
            secrets = {}
        app_id = str(secrets.get("app_id") or "").strip()
        app_secret = str(secrets.get("app_secret") or "").strip()
        missing = [k for k, v in (("app_id", app_id), ("app_secret", app_secret)) if not v]
        if missing:
            raise self.fail(
                f"飞书凭证不全，缺 {'、'.join(missing)}（本模块需要 app_id 和 app_secret 两个）。"
                f"请在 recipes.local.json 或 Web UI 里给 {self.name} 配上，"
                f"平台会通过 FRAGO_SECRETS 注入。"
            )
        return app_id, app_secret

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

    def _load_whitelist(self) -> tuple:
        try:
            config = json.loads(FRAGO_CONFIG_PATH.read_text(encoding="utf-8"))
            wl = (config.get("task_ingestion") or {}).get("whitelist", {}).get("feishu", {})
        except FileNotFoundError:
            return set(), set()
        except (OSError, json.JSONDecodeError, AttributeError) as err:
            self.warn(f"{FRAGO_CONFIG_PATH} 读不动（{err}），按「空白名单 = 全放行」继续")
            return set(), set()
        chats = {c.get("chat_id") for c in (wl.get("allowed_chats") or [])
                 if isinstance(c, dict) and c.get("chat_id")}
        senders = {s.get("sender_id") for s in (wl.get("allowed_senders") or [])
                   if isinstance(s, dict) and s.get("sender_id")}
        return chats, senders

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

    def _read_directory(self) -> dict:
        book = self.store.read_json("directory.json", default=None)
        if book is None:
            return {"chats": [], "senders": []}
        if not isinstance(book, dict):
            raise self.fail("directory.json 里不是一个对象，本模块不覆盖重建，请人来看一眼")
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
        """把观察到的一个会话（群聊或 p2p 私聊）+ 一个人合并进 directory.json。"""
        try:
            book = self._read_directory()
        except RecipeFailed as err:
            self.warn(f"名录读不动（{err}），本条不记，原文保持不动")
            return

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
            "chats": sorted(chats.values(), key=lambda c: c.get("name") or c["chat_id"]),
            "senders": [senders[k] for k in sorted(senders)],
        }
        try:
            self.store.write_json(payload, "directory.json")
        except (RecipeFailed, OSError) as err:
            self.warn(f"名录写不动：{err}")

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
        try:
            from lark_oapi.api.im.v1 import GetChatRequest
            req = GetChatRequest.builder().chat_id(chat_id).build()
            resp = self._api.im.v1.chat.get(req)
            if resp.success() and resp.data:
                return resp.data.name or chat_id
        except Exception as err:  # noqa: BLE001
            self.warn(f"取不到群名 {chat_id}：{err}")
        return chat_id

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
            mid = m.get("id", {})
            if isinstance(mid, dict):
                if mid.get("open_id") == self._bot_open_id:
                    return True
            elif mid == self._bot_open_id:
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
        payload = build_card_action_event(event)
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
        status = str(body.get("status") or "answered")
        if body.get("ok") or status in ("answered", "superseded", "expired"):
            frozen = build_frozen_card(body.get("resolved_summary"), status=status)
            return _build_card_trigger_response(toast_type, toast_content, frozen)
        return _build_card_trigger_response(toast_type, toast_content)

    # ── 事件 ───────────────────────────────────────────────────────────────

    def _on_message(self, event) -> None:
        try:
            self._handle(event)
        except Exception as err:  # noqa: BLE001
            self.warn(f"这条消息处理不了，跳过：{err}")

    def _p2p_allowed(self, chat_id: str, sender_id: str) -> bool:
        if not self._p2p_policy.get("enabled", True):
            return False
        wl_mode = self._p2p_policy.get("whitelist_mode", "open")
        if wl_mode == "whitelist_only":
            allowed_ids = set(self._p2p_policy.get("whitelist_open_ids") or [])
            if sender_id and sender_id in allowed_ids:
                return True
            if self._allowed_chats and chat_id in self._allowed_chats:
                return True
            return False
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

        # J2｜群聊走 allowed_chats 白名单；p2p 私聊走 p2p_policy 门禁。
        if chat_type == "p2p":
            if not self._p2p_allowed(chat_id, sender_id):
                return
        else:
            if self._allowed_chats and chat_id not in self._allowed_chats:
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

        # 正文和附件。
        body_text, placeholder, attachments = self._extract(
            msg_type, msg.content or "{}", msg_id
        )
        mentions = self._mentions_of(msg)

        # J3｜人白名单。空 = 全放行。名录已记。
        if self._allowed_senders and sender_id not in self._allowed_senders:
            return

        # J4｜群聊必须 @机器人 或出现 frago；1v1 私聊默认直接放行（除非配置了 require_keyword）。
        if self._needs_keyword(chat_type, chat_id, sender_id):
            if not (self._bot_mentioned(mentions)
                    or (body_text and re.search(r"frago", body_text, re.IGNORECASE))):
                self.log(f"没 @ 也没提 frago，{msg_id} 只当上下文，不投递")
                return

        # J5｜内容非空、不是 system、不是撤回提示。
        if msg_type == "system":
            return
        if "This message was recalled" in body_text or "This message was recalled" in placeholder:
            return
        clean_body = self._strip_mentions(body_text, mentions) if body_text else ""
        prompt = "\n".join(p for p in (clean_body, placeholder) if p).strip()
        if not prompt:
            return

        # P3｜引用回复：被引用的原文包成 <quoted_message> 前置到 prompt。
        parent_id = getattr(msg, "parent_id", None) or None
        if parent_id:
            quoted = self._quoted_text(parent_id)
            if quoted:
                prompt = f"<quoted_message>{quoted}</quoted_message>\n{prompt}"

        reply_context = {
            "chat_id": chat_id,
            "chat_name": chat_name,
            "chat_type": chat_type,
            "message_id": msg_id,
            "parent_message_id": parent_id,
            "sender_id": sender_id,
        }
        if chat_type == "p2p" and sender_id:
            reply_context["open_id"] = sender_id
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
