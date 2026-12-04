#!/usr/bin/env python3
# frago-recipe/1
# 本文件由 frago recipe create 生成。能力建在基类 Recipe 上，
# 落点、消息、跨模块调用、页面发布都走基类。规范：frago book recipe-creation
# /// script
# requires-python = ">=3.9"
# dependencies = ["lark-oapi"]
# ///
"""把一条消息放到飞书上（文本/图片/文件/Card 2.0），更新卡片状态，或撤回本应用发出的消息。

支持群聊（chat_id）与 1v1 私聊（open_id / p2p chat_id / receive_id_type）。
文本 / 图片 / 文件 / decision_card 是同一件事的四种形态（按参数选，见 `_pick_form`），
不是四个 mode——调用方（frago 服务端的出站投递）可以不传 mode。

三个 mode（send | recall | patch_card）均不导出，防止总线只读探问误发外呼消息。
凭证只走 FRAGO_SECRETS 这一条路，由平台注入。
本模块绝不写盘，绝不触碰落点存储。
"""

import json
import os
from pathlib import Path

from frago_recipe import Recipe

# 飞书是国内服务，带着代理打飞书会被判地域异常。
# 仅清理代理环境变量还不够：Python 的 requests / urllib 在无环境变量时会回退读取
# 操作系统级代理（macOS/Windows 系统代理），必须同时把飞书域名写入 NO_PROXY 兜底。
# 以上操作必须在 import lark_oapi 之前完成。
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

import lark_oapi as lark  # noqa: E402
from lark_oapi.api.im.v1 import (  # noqa: E402
    CreateFileRequest,
    CreateFileRequestBody,
    CreateImageRequest,
    CreateImageRequestBody,
    CreateMessageRequest,
    CreateMessageRequestBody,
    DeleteMessageRequest,
    PatchMessageRequest,
    PatchMessageRequestBody,
)

#: 后缀（小写）→ 上传时声明的 file_type。其余一律 stream，尤其是视频。
FILE_TYPE_BY_SUFFIX = {
    ".opus": "opus",
    ".pdf": "pdf",
    ".doc": "doc",
    ".docx": "doc",
    ".xls": "xls",
    ".xlsx": "xls",
    ".ppt": "ppt",
    ".pptx": "ppt",
}
DEFAULT_FILE_TYPE = "stream"

VALID_RECEIVE_ID_TYPES = ("chat_id", "open_id", "user_id", "email")
VALID_DECISION_CARD_TYPES = ("single-choice", "multi-choice", "text-answer", "choice-and-text")
MAX_CARD_JSON_BYTES = 28000


def _truncate_text(text: str, max_chars: int) -> str:
    s = str(text or "")
    if len(s) <= max_chars:
        return s
    if max_chars <= 3:
        return s[:max_chars]
    return s[: max_chars - 1].rstrip() + "…"


def _option_label(opt: dict) -> str:
    key = str(opt.get("key") or "").strip()
    label = str(opt.get("label") or key).strip()
    prefix = "[推荐] " if opt.get("recommended") else ""
    return f"{prefix}{key} · {label}" if key else f"{prefix}{label}"


def build_decision_card_2_0(card: dict, intro_text: str = "") -> dict:
    """将结构化 decision_card 构造为飞书 Card JSON 2.0 载荷（契约 §3.2）。"""
    if not isinstance(card, dict):
        raise ValueError("decision_card 必须是对象")

    card_type = str(card.get("type") or "single-choice").strip()
    if card_type not in VALID_DECISION_CARD_TYPES:
        raise ValueError(
            f"不支持的 decision_card.type: {card_type!r}（支持 {' | '.join(VALID_DECISION_CARD_TYPES)}）"
        )

    cid = str(card.get("correlation_id") or "").strip()
    question = str(card.get("question") or "").strip()
    why = str(card.get("why") or "").strip()
    from_who = str(card.get("from") or "").strip()
    request_text = str(card.get("request") or "").strip()
    changes = str(card.get("changes") or "").strip()
    draft = str(card.get("draft") or "")
    suggestions = [str(s).strip() for s in (card.get("suggestions") or []) if str(s).strip()]
    multi = bool(card.get("multi", False))
    options = [o for o in (card.get("options") or []) if isinstance(o, dict)]
    has_irreversible = any(opt.get("reversible") is False for opt in options)

    title_text = str(card.get("title") or "").strip() or (
        "请确认（含不可撤回操作）" if has_irreversible else "需要你的决策确认"
    )

    def _assemble(intro_lim: int, why_lim: int, q_lim: int, changes_lim: int) -> dict:
        elements: list[dict] = []

        intro_val = _truncate_text(str(intro_text or "").strip(), intro_lim)
        if intro_val:
            elements.append({"tag": "markdown", "content": intro_val})

        md_parts: list[str] = []
        if from_who:
            md_parts.append(f"**发起方**：{from_who}")
        if request_text:
            md_parts.append(f"**转交请求**：{_truncate_text(request_text, why_lim)}")
        if changes:
            md_parts.append(f"**变更说明**：{_truncate_text(changes, changes_lim)}")

        q_val = _truncate_text(question, q_lim)
        if q_val:
            md_parts.append(f"**{q_val}**")
        why_val = _truncate_text(why, why_lim)
        if why_val:
            md_parts.append(f"说明：{why_val}")

        if options:
            opt_lines = []
            for opt in options:
                key = str(opt.get("key") or "").strip()
                label = str(opt.get("label") or key).strip()
                effect = str(opt.get("effect") or "").strip()
                tags = []
                if opt.get("recommended"):
                    tags.append("推荐")
                if opt.get("reversible") is False:
                    tags.append("不可撤回")
                tag_str = f"（{' · '.join(tags)}）" if tags else ""
                line = f"- **{key} · {label}**{tag_str}"
                if effect:
                    line += f" —— {_truncate_text(effect, 240)}"
                opt_lines.append(line)
            md_parts.append("\n".join(opt_lines))

        if md_parts:
            elements.append({"tag": "markdown", "content": "\n\n".join(md_parts)})

        select_options = [
            {
                "text": {"tag": "plain_text", "content": _truncate_text(_option_label(opt), 80)},
                "value": str(opt.get("key") or "").strip(),
            }
            for opt in options
            if str(opt.get("key") or "").strip()
        ]

        if card_type == "single-choice":
            if card.get("allow_note"):
                form_elements: list[dict] = [
                    {
                        "tag": "select_static",
                        "name": "selected_keys",
                        "placeholder": {"tag": "plain_text", "content": "请选择一个选项"},
                        "options": select_options,
                    },
                    {
                        "tag": "input",
                        "name": "note",
                        "placeholder": {"tag": "plain_text", "content": "补充说明（可选）"},
                    },
                    {
                        "tag": "button",
                        "name": "submit_btn",
                        "text": {"tag": "plain_text", "content": "提交选择"},
                        "type": "primary",
                        "form_action_type": "submit",
                        "value": {"correlation_id": cid, "action": "submit_form"},
                    },
                ]
                elements.append({
                    "tag": "form",
                    "name": "decision_form",
                    "elements": form_elements,
                })
            else:
                for opt in options:
                    key = str(opt.get("key") or "").strip()
                    if not key:
                        continue
                    label = str(opt.get("label") or key).strip()
                    effect = str(opt.get("effect") or "").strip()
                    recommended = bool(opt.get("recommended"))
                    reversible = opt.get("reversible", True)

                    btn: dict = {
                        "tag": "button",
                        "text": {"tag": "plain_text", "content": _truncate_text(_option_label(opt), 60)},
                        "type": "danger" if reversible is False else ("primary" if recommended else "default"),
                        "value": {
                            "correlation_id": cid,
                            "key": key,
                            "action": "select_option",
                        },
                    }
                    if reversible is False:
                        btn["confirm"] = {
                            "title": {"tag": "plain_text", "content": "不可撤回操作确认"},
                            "text": {
                                "tag": "plain_text",
                                "content": _truncate_text(
                                    effect or f"确认执行 {key} · {label}？此操作不可撤回。",
                                    240,
                                ),
                            },
                        }
                    elements.append(btn)

        elif card_type == "multi-choice":
            if has_irreversible:
                elements.append({
                    "tag": "markdown",
                    "content": "⚠ 所列选项包含不可撤回操作，请仔细核对后再提交。",
                })
            elements.append({
                "tag": "form",
                "name": "decision_form",
                "elements": [
                    {
                        "tag": "multi_select_static",
                        "name": "selected_keys",
                        "placeholder": {"tag": "plain_text", "content": "请勾选一个或多个选项"},
                        "options": select_options,
                    },
                    {
                        "tag": "input",
                        "name": "note",
                        "placeholder": {"tag": "plain_text", "content": "补充说明（可选）"},
                    },
                    {
                        "tag": "button",
                        "name": "submit_btn",
                        "text": {"tag": "plain_text", "content": "提交多选"},
                        "type": "primary",
                        "form_action_type": "submit",
                        "value": {"correlation_id": cid, "action": "submit_form"},
                    },
                ],
            })

        elif card_type == "text-answer":
            for sug in suggestions[:5]:
                elements.append({
                    "tag": "button",
                    "text": {"tag": "plain_text", "content": _truncate_text(sug, 60)},
                    "type": "default",
                    "value": {
                        "correlation_id": cid,
                        "action": "quick_suggestion",
                        "suggestion_text": sug,
                    },
                })
            input_el: dict = {
                "tag": "input",
                "name": "answer_text",
                "placeholder": {"tag": "plain_text", "content": "请输入答复内容"},
            }
            if draft:
                input_el["default_value"] = _truncate_text(draft, 1200)
            elements.append({
                "tag": "form",
                "name": "decision_form",
                "elements": [
                    input_el,
                    {
                        "tag": "button",
                        "name": "submit_btn",
                        "text": {"tag": "plain_text", "content": "提交答复"},
                        "type": "primary",
                        "form_action_type": "submit",
                        "value": {"correlation_id": cid, "action": "submit_form"},
                    },
                ],
            })

        else:  # choice-and-text
            selector_tag = "multi_select_static" if multi else "select_static"
            input_el = {
                "tag": "input",
                "name": "answer_text",
                "placeholder": {"tag": "plain_text", "content": "可补充说明或直接修改草稿"},
            }
            if draft:
                input_el["default_value"] = _truncate_text(draft, 1200)
            elements.append({
                "tag": "form",
                "name": "decision_form",
                "elements": [
                    {
                        "tag": selector_tag,
                        "name": "selected_keys",
                        "placeholder": {"tag": "plain_text", "content": "请选择选项"},
                        "options": select_options,
                    },
                    input_el,
                    {
                        "tag": "button",
                        "name": "submit_btn",
                        "text": {"tag": "plain_text", "content": "提交决策"},
                        "type": "primary",
                        "form_action_type": "submit",
                        "value": {"correlation_id": cid, "action": "submit_form"},
                    },
                ],
            })

        return {
            "schema": "2.0",
            "config": {"update_multi": True},
            "header": {
                "title": {"tag": "plain_text", "content": title_text},
                "template": "orange" if has_irreversible else "blue",
            },
            "body": {"elements": elements},
        }

    limits = (
        (6000, 4000, 1500, 3000),
        (2000, 1500, 800, 1200),
        (600, 600, 400, 500),
        (200, 250, 200, 200),
    )
    payload = _assemble(*limits[0])
    for lim in limits[1:]:
        if len(json.dumps(payload, ensure_ascii=False).encode("utf-8")) <= MAX_CARD_JSON_BYTES:
            break
        payload = _assemble(*lim)
    return payload


def build_frozen_card_2_0(status: str = "answered", summary_text: str = "", title: str = "") -> dict:
    """生成不可点击的只读冻结态 Card 2.0（不含任何 button / form / input / select）。"""
    st = str(status or "answered").strip()
    if st == "answered":
        default_title, template = "已提交决策", "green"
    elif st == "superseded":
        default_title, template = "已在对话/WebUI 中处理，本卡失效", "grey"
    else:
        default_title, template = "决策卡已失效", "grey"

    final_title = str(title or "").strip() or default_title
    body_text = str(summary_text or "").strip() or f"当前状态：{st}"
    return {
        "schema": "2.0",
        "config": {"update_multi": True},
        "header": {
            "title": {"tag": "plain_text", "content": final_title},
            "template": template,
        },
        "body": {
            "elements": [
                {"tag": "markdown", "content": body_text},
            ]
        },
    }


class FeishuSendMessage(Recipe):
    """飞书出站：发送消息（群聊/1v1/Card 2.0）、原地更新卡片，或撤回本应用消息。"""

    name = "feishu_send_message"
    version = "3.0.0"

    default_mode = "send"

    #: 当仅给出 open_id 且未强制 receive_id_type="open_id" 时，只读查询 stream 名录反查 p2p chat_id。
    imports = {
        "feishu_stream_messages": ("directory",),
    }

    # ── mode 怎么定 ────────────────────────────────────────────────────────

    def resolve_mode(self) -> str:
        """把老参数 `action` 归一成 `mode`，再交给基类。"""
        asked_mode = str(self.params.get("mode") or "").strip()
        asked_action = str(self.params.get("action") or "").strip()

        if asked_action:
            if asked_action not in self.modes:
                raise self.fail(
                    f"未知 action: {asked_action}（本模块支持 "
                    f"{' | '.join(self.modes)}）。action 是 mode 的老名字，"
                    f"不认识的值 NEVER 落到默认那条路上。"
                )
            if asked_mode and asked_mode != asked_action:
                raise self.fail(
                    f"mode 与 action 打架：mode={asked_mode}，action={asked_action}。"
                    f"两个都给就必须一致——NEVER 由本模块替调用方挑一个。"
                )
            self.params = {**self.params, "mode": asked_action}

        return super().resolve_mode()

    # ── send ───────────────────────────────────────────────────────────────

    def mode_send(self) -> dict:
        """往群聊或 1v1 私聊发一条消息/交互卡。**不可逆**。

        顺序是定死的：先把参数验完，再加载凭证，再触网。
        """
        receive_id_type, receive_id, open_id, form, payload = self._guard_send()
        client = self._client()

        out_base: dict = {
            "receive_id_type": receive_id_type,
            "receive_id": receive_id,
            "form": form,
        }
        if receive_id_type == "chat_id":
            out_base["chat_id"] = receive_id
        if open_id:
            out_base["open_id"] = open_id

        if form == "decision_card":
            card_obj = payload["card"]
            intro_text = payload["intro_text"]
            card_json = build_decision_card_2_0(card_obj, intro_text=intro_text)
            self.progress("发送交互卡片 (Card 2.0)", step=1, of=1)
            message_id = self._create_message(
                client, receive_id, "interactive", card_json, receive_id_type=receive_id_type
            )
            return {
                **out_base,
                "message_id": message_id,
                "correlation_id": str(card_obj.get("correlation_id") or ""),
            }

        if form == "file":
            path = Path(payload)
            file_type = FILE_TYPE_BY_SUFFIX.get(path.suffix.lower(), DEFAULT_FILE_TYPE)
            self.progress(f"上传文件（file_type={file_type}）", step=1, of=2)
            file_key = self._upload_file(client, path, file_type)
            self.progress("发送文件消息", step=2, of=2)
            message_id = self._create_message(
                client, receive_id, "file", {"file_key": file_key}, receive_id_type=receive_id_type
            )
            return {
                **out_base,
                "message_id": message_id,
                "file_key": file_key,
                "file_type": file_type,
            }

        if form == "image":
            self.progress("上传图片", step=1, of=2)
            image_key = self._upload_image(client, Path(payload))
            self.progress("发送图片消息", step=2, of=2)
            message_id = self._create_message(
                client, receive_id, "image", {"image_key": image_key}, receive_id_type=receive_id_type
            )
            return {
                **out_base,
                "message_id": message_id,
                "image_key": image_key,
            }

        self.progress("发送文本消息", step=1, of=1)
        message_id = self._create_message(
            client, receive_id, "text", {"text": payload}, receive_id_type=receive_id_type
        )
        return {**out_base, "message_id": message_id}

    # ── recall ─────────────────────────────────────────────────────────────

    def mode_recall(self) -> dict:
        """按 message_id 撤掉本应用自己发的那一条。**不可逆**，且群里留痕。"""
        message_id = str(self.params.get("message_id") or "").strip()
        if not message_id:
            raise self.fail("参数不过关（1 处）：\n  message_id: 没给，撤回只认消息 id")

        client = self._client()
        self.progress("撤回消息", step=1, of=1)
        response = client.im.v1.message.delete(
            DeleteMessageRequest.builder().message_id(message_id).build()
        )
        if not response.success():
            raise self.fail(
                f"撤回失败：code={response.code}, msg={response.msg}。"
                f"那条消息还在。飞书只允许撤回本应用自己发的消息。"
            )
        return {"message_id": message_id, "recalled": True}

    # ── patch_card ─────────────────────────────────────────────────────────

    def mode_patch_card(self) -> dict:
        """原地刷新历史交互卡片为只读冻结态（契约 §3.4）。非卡片或已撤回时告警不致命。"""
        message_id = str(self.params.get("message_id") or "").strip()
        if not message_id:
            raise self.fail("参数不过关（1 处）：\n  message_id: 没给，patch_card 必须指定消息 id")

        status = str(self.params.get("status") or "answered").strip()
        summary_text = str(self.params.get("summary_text") or "").strip()
        title = str(self.params.get("title") or "").strip()
        frozen_card = build_frozen_card_2_0(status=status, summary_text=summary_text, title=title)

        client = self._client()
        self.progress("更新卡片状态", step=1, of=1)
        body = (
            PatchMessageRequestBody.builder()
            .content(json.dumps(frozen_card, ensure_ascii=False))
            .build()
        )
        response = client.im.v1.message.patch(
            PatchMessageRequest.builder().message_id(message_id).request_body(body).build()
        )
        if not response.success():
            detail = f"code={response.code}, msg={response.msg}"
            self.warn(f"更新卡片失败（非致命，消息可能非卡片或已撤回）：{detail}")
            return {
                "message_id": message_id,
                "patched": False,
                "status": status,
                "warning": detail,
            }
        return {"message_id": message_id, "patched": True, "status": status}

    # ── 参数这一关 ─────────────────────────────────────────────────────────

    def _guard_send(self) -> tuple:
        """把 send 这条路上的毛病一次报全，返回 (receive_id_type, receive_id, open_id, form, payload)。"""
        problems = []

        explicit_type = str(self.params.get("receive_id_type") or "").strip()
        if explicit_type and explicit_type not in VALID_RECEIVE_ID_TYPES:
            problems.append(
                f"receive_id_type: 不支持的值 {explicit_type!r}（支持 {' | '.join(VALID_RECEIVE_ID_TYPES)}）"
            )

        receive_id_type, receive_id, open_id = self._resolve_target()
        if not receive_id:
            problems.append("chat_id / open_id / receive_id: 均未提供，reply_context 里也没有")

        form = self._pick_form()
        payload = None

        if form == "decision_card":
            raw_card = self.params.get("decision_card")
            if isinstance(raw_card, str):
                try:
                    raw_card = json.loads(raw_card)
                except json.JSONDecodeError as err:
                    problems.append(f"decision_card: JSON 解析失败：{err}")
                    raw_card = None
            if raw_card is not None and not isinstance(raw_card, dict):
                problems.append("decision_card: 必须是对象")
            elif isinstance(raw_card, dict):
                ctype = str(raw_card.get("type") or "single-choice").strip()
                if ctype not in VALID_DECISION_CARD_TYPES:
                    problems.append(
                        f"decision_card.type: 不支持 {ctype!r}（支持 {' | '.join(VALID_DECISION_CARD_TYPES)}）"
                    )
                if not str(raw_card.get("question") or "").strip():
                    problems.append("decision_card.question: 不能为空")
                intro = self._resolve_text()
                payload = {"card": raw_card, "intro_text": intro}
        elif form == "file":
            given = str(self.params.get("file_path") or "").strip()
            if not Path(given).exists():
                problems.append(f"file_path: 文件不存在：{given}")
            payload = given
        elif form == "image":
            given = str(self.params.get("image_path") or "").strip()
            if not Path(given).exists():
                problems.append(f"image_path: 文件不存在：{given}")
            payload = given
        else:
            payload = self._resolve_text()
            if not payload:
                problems.append(
                    "text: 没给正文，status / result_summary / error 那套模板也凑不出来"
                )

        if problems:
            listed = "\n".join(f"  {p}" for p in problems)
            raise self.fail(f"参数不过关（{len(problems)} 处）：\n{listed}")

        return receive_id_type, receive_id, open_id, form, payload

    def _lookup_p2p_chat_id(self, open_id: str) -> str:
        """只读查询 feishu_stream_messages 名录，反查 open_id 对应的 p2p chat_id。"""
        if not open_id:
            return ""
        try:
            res = self.ask("feishu_stream_messages", "directory", timeout=5)
        except Exception:  # noqa: BLE001
            return ""
        if not isinstance(res, dict):
            return ""
        for ch in res.get("chats") or []:
            if (
                isinstance(ch, dict)
                and ch.get("chat_type") == "p2p"
                and str(ch.get("open_id") or "").strip() == open_id
                and str(ch.get("chat_id") or "").strip()
            ):
                return str(ch["chat_id"]).strip()
        return ""

    def _resolve_target(self) -> tuple[str, str, str]:
        """解析发送目标，返回 (receive_id_type, receive_id, open_id)。"""
        explicit_type = str(self.params.get("receive_id_type") or "").strip()
        receive_id = str(self.params.get("receive_id") or "").strip()
        chat_id = str(self.params.get("chat_id") or "").strip()
        open_id = str(self.params.get("open_id") or "").strip()

        context = self.params.get("reply_context")
        ctx_chat_id = ""
        ctx_open_id = ""
        if isinstance(context, dict):
            ctx_chat_id = str(context.get("chat_id") or "").strip()
            ctx_open_id = str(context.get("open_id") or "").strip()

        eff_open_id = open_id or ctx_open_id

        if receive_id:
            rtype = explicit_type or "chat_id"
            if rtype == "open_id" and not eff_open_id:
                eff_open_id = receive_id
            return rtype, receive_id, eff_open_id

        if chat_id:
            return "chat_id", chat_id, eff_open_id

        if ctx_chat_id:
            return "chat_id", ctx_chat_id, eff_open_id

        if eff_open_id:
            if explicit_type == "open_id":
                return "open_id", eff_open_id, eff_open_id
            p2p_chat = self._lookup_p2p_chat_id(eff_open_id)
            if p2p_chat:
                return "chat_id", p2p_chat, eff_open_id
            return "open_id", eff_open_id, eff_open_id

        return explicit_type or "chat_id", "", ""

    def _pick_form(self) -> str:
        """形态按参数选，优先级 decision_card > file_path > image_path > text。

        decision_card 与 text 同时存在时，text 作为卡片导语（intro_text），不算冲突。
        """
        has_card = bool(self.params.get("decision_card"))
        has_file = bool(str(self.params.get("file_path") or "").strip())
        has_image = bool(str(self.params.get("image_path") or "").strip())
        has_text = bool(str(self.params.get("text") or "").strip())

        if has_card:
            conflicts = [n for n, flag in (("file_path", has_file), ("image_path", has_image)) if flag]
            if conflicts:
                self.warn(
                    f"同时给了 decision_card 与 {'、'.join(conflicts)}，"
                    f"按优先级 decision_card > file_path > image_path > text，本次走的是 decision_card"
                )
            return "decision_card"

        given = [
            n
            for n, flag in (("file_path", has_file), ("image_path", has_image), ("text", has_text))
            if flag
        ]
        form = "text"
        if has_file:
            form = "file"
        elif has_image:
            form = "image"

        if len(given) >= 2:
            self.warn(
                f"同时给了 {len(given)} 个形态参数（{'、'.join(given)}），"
                f"按优先级 decision_card > file_path > image_path > text，本次走的是 {form}"
            )
        return form

    def _resolve_text(self) -> str:
        """文本正文的取法，保持向后兼容。"""
        direct = str(self.params.get("text") or "").strip()
        if direct:
            return self.params["text"]

        if "status" in self.params and "reply_context" in self.params:
            summary = str(self.params.get("result_summary") or "").strip()
            if summary:
                return self.params["result_summary"]
            error = str(self.params.get("error") or "").strip()
            if error:
                return f"执行失败：{self.params['error']}"
            return f"任务已{self.params.get('status')}"

        return ""

    # ── 跟飞书说话 ─────────────────────────────────────────────────────────

    def _client(self):
        """凭证只有 FRAGO_SECRETS 这一条路，由平台注入。"""
        try:
            secrets = json.loads(os.environ.get("FRAGO_SECRETS") or "{}")
        except json.JSONDecodeError as err:
            raise self.fail(f"FRAGO_SECRETS 解不动：{err}") from err
        if not isinstance(secrets, dict):
            secrets = {}

        app_id = str(secrets.get("app_id") or "").strip()
        app_secret = str(secrets.get("app_secret") or "").strip()
        if not app_id or not app_secret:
            raise self.fail(
                "飞书凭证没拿到：FRAGO_SECRETS 里缺 app_id / app_secret。"
                "去 ~/.frago/recipes.local.json 或 Web UI 里给 feishu_send_message 配上。"
                "当前它是一条指向 feishu_stream_messages 的 $ref——收发共用同一个飞书应用，"
                "NEVER 另配一份：两份凭证就是两个机器人。"
            )

        return (
            lark.Client.builder()
            .app_id(app_id)
            .app_secret(app_secret)
            .domain(lark.FEISHU_DOMAIN)
            .log_level(lark.LogLevel.WARNING)
            .build()
        )

    def _upload_image(self, client, path: Path) -> str:
        body = CreateImageRequestBody.builder().image_type("message")
        with open(path, "rb") as fh:
            response = client.im.v1.image.create(
                CreateImageRequest.builder().request_body(body.image(fh).build()).build()
            )
        if not response.success():
            raise self.fail(f"上传图片失败：code={response.code}, msg={response.msg}")
        return response.data.image_key

    def _upload_file(self, client, path: Path, file_type: str) -> str:
        body = (
            CreateFileRequestBody.builder()
            .file_type(file_type)
            .file_name(path.name)
        )
        with open(path, "rb") as fh:
            response = client.im.v1.file.create(
                CreateFileRequest.builder().request_body(body.file(fh).build()).build()
            )
        if not response.success():
            raise self.fail(f"上传文件失败：code={response.code}, msg={response.msg}")
        return response.data.file_key

    def _create_message(
        self,
        client,
        receive_id: str,
        msg_type: str,
        content: dict,
        receive_id_type: str = "chat_id",
    ) -> str:
        """向目标 receive_id（chat_id / open_id / user_id / email）独立发一条新消息。"""
        body = (
            CreateMessageRequestBody.builder()
            .receive_id(receive_id)
            .msg_type(msg_type)
            .content(json.dumps(content, ensure_ascii=False))
            .build()
        )
        response = client.im.v1.message.create(
            CreateMessageRequest.builder()
            .receive_id_type(receive_id_type)
            .request_body(body)
            .build()
        )
        if not response.success():
            raise self.fail(f"发送失败：code={response.code}, msg={response.msg}")
        return response.data.message_id if response.data else None


FeishuSendMessage.main()
