"""Task Lifecycle — outbound delivery (spec 20260627 Phase 3: 去账本).

去账本后，本模块只剩"出去投递"这一个无状态薄动作：把 agent 的最终文本按 channel
查 notify_recipe 推回去。reply_context 由调用方（入队消息 / PrimaryAgentService 的
conv_key→reply_context 缓存）携带，不再 task_id→board.Task→reply_context。
"""

import inspect
import json
import logging
import shutil
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

FRAGO_HOME = Path.home() / ".frago"
PROJECTS_DIR = FRAGO_HOME / "projects"
CONFIG_FILE = FRAGO_HOME / "config.json"


class TaskLifecycle:
    """Outbound delivery coordinator (Phase 3: stateless, no board).

    Not a singleton — instantiated by PrimaryAgentService.
    """

    def __init__(self) -> None:
        pass

    _FORMATTING_INPUT_KEYS: tuple[str, ...] = (
        "render_mode",
        "card_title",
        "card_subtitle",
        "card_theme",
        "inline_images",
        "action_links",
        "collapsible_sections",
        "reply_to_message_id",
        "clean_local_paths",
    )

    @staticmethod
    def _merge_reply_context(
        reply_params: dict[str, Any], reply_context: dict[str, Any],
    ) -> dict[str, Any]:
        """Build full notify-recipe params: text + reply_context + preserved attachments/cards/formatting."""
        full: dict[str, Any] = {
            "text": reply_params.get("text", ""),
            "reply_context": reply_context,
        }
        for k in (
            "html_body",
            "file_path",
            "image_path",
            "decision_card",
            "render_mode",
            "card_title",
            "card_subtitle",
            "card_theme",
            "inline_images",
            "action_links",
            "collapsible_sections",
            "reply_to_message_id",
        ):
            if reply_params.get(k):
                full[k] = reply_params[k]
        if reply_params.get("clean_local_paths") is not None:
            full["clean_local_paths"] = bool(reply_params["clean_local_paths"])
        return full

    @staticmethod
    def _recipe_supports_input(
        runner: Any,
        notify_recipe: str,
        input_name: str,
        *,
        default_when_unknown: bool = False,
    ) -> bool:
        """探测渠道通知配方是否声明了指定入参（泛化能力协商，老配方零报错降级）。"""
        registry = getattr(runner, "registry", None)
        if registry is None:
            return default_when_unknown
        try:
            recipe = registry.find(notify_recipe)
        except Exception:
            return default_when_unknown
        inputs = getattr(getattr(recipe, "metadata", None), "inputs", None)
        if isinstance(inputs, dict):
            return input_name in inputs
        return default_when_unknown

    @classmethod
    def _recipe_supports_decision_card(cls, runner: Any, notify_recipe: str) -> bool:
        """探测渠道通知配方是否声明了 ``decision_card`` 入参；未声明则降级纯文本。"""
        return cls._recipe_supports_input(
            runner,
            notify_recipe,
            "decision_card",
            default_when_unknown=True,
        )

    @classmethod
    def _negotiate_formatting_params(
        cls,
        runner: Any,
        notify_recipe: str,
        params: dict[str, Any],
    ) -> tuple[dict[str, Any], bool, str | None]:
        """按目标配方元数据按需透传 v4 排版参数；老配方自动退化为纯文本。"""
        negotiated = dict(params)
        has_v4_keys = any(k in negotiated for k in cls._FORMATTING_INPUT_KEYS)
        if not has_v4_keys:
            return negotiated, False, None

        if not cls._recipe_supports_input(
            runner,
            notify_recipe,
            "render_mode",
            default_when_unknown=True,
        ):
            for key in cls._FORMATTING_INPUT_KEYS:
                negotiated.pop(key, None)
            return negotiated, True, "recipe_missing_render_mode"

        for key in cls._FORMATTING_INPUT_KEYS:
            if key in negotiated and not cls._recipe_supports_input(
                runner,
                notify_recipe,
                key,
                default_when_unknown=True,
            ):
                negotiated.pop(key, None)
        return negotiated, False, None

    @staticmethod
    def _extract_render_telemetry(
        run_res: Any,
        *,
        send_params: dict[str, Any],
        negotiated_degraded: bool,
        negotiated_reason: str | None,
    ) -> tuple[str, bool, str | None]:
        data_payload = (
            run_res.get("data")
            if isinstance(run_res, dict) and isinstance(run_res.get("data"), dict)
            else (run_res if isinstance(run_res, dict) else {})
        )
        raw_fmt = str(data_payload.get("actual_render_format") or "").strip()
        if not raw_fmt:
            if send_params.get("decision_card"):
                raw_fmt = "decision_card"
            elif send_params.get("file_path"):
                raw_fmt = "file"
            elif send_params.get("image_path"):
                raw_fmt = "image"
            else:
                mode = str(send_params.get("render_mode") or "").strip().lower()
                if mode == "card":
                    raw_fmt = "card_v2"
                elif mode == "post":
                    raw_fmt = "rich_post"
                else:
                    raw_fmt = "plain_text"
        degraded = bool(data_payload.get("degraded") or negotiated_degraded)
        reason = data_payload.get("degrade_reason") or negotiated_reason
        return raw_fmt, degraded, (str(reason) if reason else None)

    @staticmethod
    def _degrade_decision_card_to_text(params: dict[str, Any]) -> dict[str, Any]:
        """将不支持卡片的配方调用降级为 ``fallback_text`` 纯文本。"""
        from frago.decision_inbox.card_parser import render_decision_card_fallback_text

        degraded = dict(params)
        card = degraded.pop("decision_card", None)
        if isinstance(card, dict):
            fallback = str(card.get("fallback_text") or "").strip()
            if not fallback:
                fallback = render_decision_card_fallback_text(card)
            base_text = str(degraded.get("text") or "").strip()
            if base_text and fallback:
                degraded["text"] = f"{base_text}\n\n{fallback}"
            elif fallback:
                degraded["text"] = fallback
        return degraded

    @staticmethod
    def _extract_external_message_id(run_res: Any) -> str | None:
        if not isinstance(run_res, dict):
            return None
        data_payload = run_res.get("data") if isinstance(run_res.get("data"), dict) else {}
        raw_ext = (
            data_payload.get("external_message_id")
            or data_payload.get("message_id")
            or run_res.get("external_message_id")
            or run_res.get("message_id")
        )
        return str(raw_ext).strip() if raw_ext else None

    @staticmethod
    def _read_channel_delivery_from_config(channel: str) -> tuple[str | None, str | None]:
        if not CONFIG_FILE.is_file():
            return None, None
        raw = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        channels = (raw.get("task_ingestion") or {}).get("channels") or []
        for ch in channels:
            if ch.get("name") == channel:
                from frago.channel_outbound_guard import resolve_channel_secret_profile

                prof, _allow_default = resolve_channel_secret_profile(channel, ch)
                return ch.get("notify_recipe"), prof
        return None, None

    @staticmethod
    def _resolve_channel_delivery(channel: str) -> tuple[str | None, str | None]:
        """查 channel 的 (notify_recipe, secret_profile)（config.json）。无则 (None, None)。"""
        return TaskLifecycle._read_channel_delivery_from_config(channel)

    @staticmethod
    def _resolve_notify_recipe(channel: str) -> str | None:
        """查 channel 的 notify_recipe（config.json）。无则 None。"""
        notify_recipe, _ = TaskLifecycle._read_channel_delivery_from_config(channel)
        return notify_recipe

    @staticmethod
    def _invoke_runner(
        runner: Any,
        notify_recipe: str,
        *,
        params: dict[str, Any],
        secret_profile: str | None = None,
        readable_files: list[Path] | None = None,
        allow_default_secret_profile: bool = False,
    ) -> Any:
        """Invoke ``runner.run`` passing ``secret_profile``, ``readable_files`` and explicit default-slot opt-in when supported."""
        run_fn = runner.run
        kwargs: dict[str, Any] = {"params": params}
        try:
            sig = inspect.signature(run_fn)
            has_varkw = any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
            )
            if has_varkw or "secret_profile" in sig.parameters:
                kwargs["secret_profile"] = secret_profile
            if readable_files and (has_varkw or "readable_files" in sig.parameters):
                kwargs["readable_files"] = list(readable_files)
            if "allow_default_secret_profile" in sig.parameters:
                kwargs["allow_default_secret_profile"] = bool(allow_default_secret_profile)
        except (TypeError, ValueError):
            kwargs["secret_profile"] = secret_profile
            if readable_files:
                kwargs["readable_files"] = list(readable_files)
        return run_fn(notify_recipe, **kwargs)

    @staticmethod
    def _prepare_attachment(
        att: dict[str, Any], reply_context: dict[str, Any] | None,
    ) -> tuple[dict[str, Any], Path, Path | None]:
        """Validate & prepare one outbox attachment for controlled single-file delivery.

        Returns ``(params, granted_real_file_path, staging_dir_to_cleanup)``.
        Raises ``AttachmentSecurityError`` on missing files, sensitive blacklist
        hits, symlink escapes, special files or directory packing limit errors.
        """
        from frago.recipes.attachment_security import (
            AttachmentSecurityError,
            pack_directory_safely,
            validate_controlled_file_path,
        )

        kind = str(att.get("kind") or "file").strip() or "file"
        raw_path = str(att.get("path") or "").strip()
        if not raw_path:
            raise AttachmentSecurityError("附件路径为空", path="", code="INVALID_PATH")

        params: dict[str, Any] = {}
        if reply_context:
            params["reply_context"] = reply_context

        staging_dir: Path | None = None
        if kind == "dir":
            staging_dir, zip_path = pack_directory_safely(raw_path)
            params["file_path"] = str(zip_path)
            return params, zip_path, staging_dir

        real_file = validate_controlled_file_path(raw_path, allow_dir=False)
        if kind == "image":
            params["image_path"] = str(real_file)
        else:
            params["file_path"] = str(real_file)
        return params, real_file, None

    @staticmethod
    def _attachment_params(
        att: dict[str, Any], reply_context: dict[str, Any] | None,
    ) -> dict[str, Any] | None:
        """Backward-compatible wrapper returning prepared params or None on error."""
        try:
            params, _real, _staging = TaskLifecycle._prepare_attachment(att, reply_context)
            return params
        except Exception:
            return None

    def deliver(
        self,
        channel: str,
        reply_params: dict[str, Any],
        *,
        reply_context: dict[str, Any] | None = None,
        attachments: list[dict[str, Any]] | None = None,
        bubble_segments: list[dict[str, Any]] | None = None,
        bubble_delay_seconds: float = 0.0,
        sleep_fn: Any = None,
        task_id: str = "",  # noqa: ARG002 — accepted for call-site compat, unused
        msg_id: str = "",  # noqa: ARG002
    ) -> dict[str, Any]:
        """Push text back to a channel via notify recipe. Returns {"status": ...}.

        Phase 3: reply_context comes from the caller (inbound queue message or
        PrimaryAgentService's conv_key→reply_context cache); no board lookup.

        Phase 8（spec 20260627 交付即核心）：``attachments`` 是该 conv outbox drain
        出的制品（``{"kind","path"}`` 列表）。文本作一条消息先发，每条制品作为独立的
        notify 调用随后发（飞书 recipe 单文件投递、模式 file>image>text），文本+制品
        一起送达才算一次完整响应。每条附件仅对其解析后的单个真实文件授予只读沙盒权，
        目录附件经安全打包至 0700 独立暂存目录并在发送完毕/异常后立即清理；多附件部分
        失败时精确记录 ``sent_attachments`` 与 ``failed_attachments``，不重发已成功项。
        """
        if channel == "cli":
            return {"status": "ok", "text_delivered": True, "sent_attachments": [], "failed_attachments": []}

        if reply_context:
            reply_params = self._merge_reply_context(reply_params, reply_context)

        text_delivered = False
        sent_attachments: list[dict[str, Any]] = []
        failed_attachments: list[dict[str, Any]] = []
        external_message_id: str | None = None
        actual_render_format: str = "plain_text"
        degraded: bool = False
        degrade_reason: str | None = None

        try:
            notify_recipe, secret_profile = self._resolve_channel_delivery(channel)
            if not notify_recipe:
                notify_recipe = self._resolve_notify_recipe(channel)
            if not notify_recipe:
                logger.warning("No notify_recipe configured for channel %s", channel)
                return {
                    "status": "error",
                    "error": f"no notify_recipe for {channel}",
                    "text_delivered": False,
                    "sent_attachments": [],
                    "failed_attachments": [],
                }
            # Authoritative channel slot resolution (DEF-02 single source of truth):
            # multi-instance `feishu:<slug>` MUST derive `<slug>` and NEVER allow default-slot fallback;
            # only bare unprefixed channels without `:` (e.g. `feishu`) and without secret_profile allow default slot.
            from frago.channel_outbound_guard import resolve_channel_secret_profile

            secret_profile, allow_default_slot = resolve_channel_secret_profile(
                channel,
                explicit_secret_profile=secret_profile,
            )

            from frago.recipes.attachment_security import validate_controlled_file_path
            from frago.recipes.exceptions import RecipeValidationError
            from frago.recipes.runner import RecipeRunner
            runner = RecipeRunner()

            decision_card = reply_params.get("decision_card")
            has_card = isinstance(decision_card, dict) and bool(decision_card)
            has_text = bool((reply_params.get("text") or "").strip())
            has_inline_media = bool(
                str(reply_params.get("file_path") or "").strip()
                or str(reply_params.get("image_path") or "").strip()
            )
            remaining_attachments: list[dict[str, Any]] = list(attachments or [])
            promoted_images: list[dict[str, Any]] = []
            trailing_decision_anchor: dict[str, Any] | None = None
            delivered_bubbles: int = 0

            # Chat Bubble Mode (Step 2): sequentially deliver content bubbles with gentle pacing,
            # then deliver real attachments after the last bubble, and anchor any decision_card LAST.
            if bubble_segments:
                import time as _time

                do_sleep = sleep_fn if callable(sleep_fn) else _time.sleep
                delay_s = max(0.0, float(bubble_delay_seconds or 0.0))
                content_bubbles: list[dict[str, Any]] = []
                for raw_seg in bubble_segments:
                    if not isinstance(raw_seg, dict):
                        continue
                    if raw_seg.get("_is_decision_card_anchor"):
                        trailing_decision_anchor = {
                            k: v for k, v in raw_seg.items() if not k.startswith("_")
                        }
                    else:
                        content_bubbles.append(
                            {k: v for k, v in raw_seg.items() if not k.startswith("_")}
                        )

                for b_idx, seg_raw in enumerate(content_bubbles):
                    if b_idx > 0 and delay_s > 0.0:
                        do_sleep(delay_s)
                    seg_merged = (
                        self._merge_reply_context(seg_raw, reply_context)
                        if reply_context
                        else dict(seg_raw)
                    )
                    seg_params, neg_degraded, neg_reason = self._negotiate_formatting_params(
                        runner, notify_recipe, seg_merged
                    )
                    if neg_degraded:
                        degraded = True
                        degrade_reason = degrade_reason or neg_reason
                    run_res = self._invoke_runner(
                        runner,
                        notify_recipe,
                        params=seg_params,
                        secret_profile=secret_profile,
                        allow_default_secret_profile=allow_default_slot,
                    )
                    text_delivered = True
                    delivered_bubbles += 1
                    seg_ext_id = self._extract_external_message_id(run_res)
                    if seg_ext_id:
                        external_message_id = seg_ext_id
                    seg_fmt, seg_deg, seg_reason = self._extract_render_telemetry(
                        run_res,
                        send_params=seg_params,
                        negotiated_degraded=neg_degraded,
                        negotiated_reason=neg_reason,
                    )
                    actual_render_format = seg_fmt
                    degraded = degraded or seg_deg
                    if seg_reason:
                        degrade_reason = degrade_reason or seg_reason
            elif has_text or has_card or has_inline_media:
                send_params, neg_degraded, neg_reason = self._negotiate_formatting_params(
                    runner,
                    notify_recipe,
                    dict(reply_params),
                )
                if neg_degraded:
                    degraded = True
                    degrade_reason = neg_reason
                    logger.info(
                        "Recipe %s does not declare render_mode; falling back to plain text",
                        notify_recipe,
                    )

                inline_readable: list[Path] = []
                for media_key in ("file_path", "image_path"):
                    raw_media = str(send_params.get(media_key) or "").strip()
                    if raw_media:
                        real_media = validate_controlled_file_path(raw_media, allow_dir=False)
                        send_params[media_key] = str(real_media)
                        if real_media not in inline_readable:
                            inline_readable.append(real_media)

                # 若显式携带 inline_images，逐一复走单文件受控只读放行（C5）
                explicit_inline = send_params.get("inline_images")
                if isinstance(explicit_inline, list) and explicit_inline:
                    validated_explicit: list[str] = []
                    for img_raw in explicit_inline:
                        real_img = validate_controlled_file_path(str(img_raw), allow_dir=False)
                        validated_explicit.append(str(real_img))
                        if real_img not in inline_readable:
                            inline_readable.append(real_img)
                    send_params["inline_images"] = validated_explicit

                # 当目标配方声明了 inline_images 且本轮走阅读卡时，把 outbox 图片合入同一张卡片图文混排
                can_promote_images = (
                    not has_card
                    and not has_inline_media
                    and str(send_params.get("render_mode") or "").strip().lower() in ("auto", "card")
                    and self._recipe_supports_input(
                        runner,
                        notify_recipe,
                        "inline_images",
                        default_when_unknown=False,
                    )
                )
                if can_promote_images and remaining_attachments:
                    kept_attachments: list[dict[str, Any]] = []
                    card_inline_paths: list[str] = list(send_params.get("inline_images") or [])
                    for att in remaining_attachments:
                        kind = str(att.get("kind") or "file").strip() or "file"
                        raw_path = str(att.get("path") or "").strip()
                        if kind != "image":
                            kept_attachments.append(att)
                            continue
                        try:
                            real_img = validate_controlled_file_path(raw_path, allow_dir=False)
                            card_inline_paths.append(str(real_img))
                            if real_img not in inline_readable:
                                inline_readable.append(real_img)
                            promoted_images.append(
                                {
                                    "kind": "image",
                                    "path": raw_path,
                                    "resolved_path": str(real_img),
                                    "inline_in_card": True,
                                }
                            )
                        except Exception as img_err:
                            logger.warning(
                                "deliver: inline image validation failed (channel=%s, path=%s): %s",
                                channel,
                                raw_path,
                                img_err,
                            )
                            failed_attachments.append(
                                {
                                    "kind": "image",
                                    "path": raw_path,
                                    "error": str(img_err),
                                }
                            )
                    if card_inline_paths:
                        send_params["inline_images"] = card_inline_paths
                    remaining_attachments = kept_attachments

                if has_card and not self._recipe_supports_decision_card(runner, notify_recipe):
                    logger.info(
                        "Recipe %s does not declare decision_card input; degrading to fallback_text",
                        notify_recipe,
                    )
                    send_params = self._degrade_decision_card_to_text(send_params)
                    degraded = True
                    degrade_reason = degrade_reason or "recipe_missing_decision_card"

                logger.info(
                    "Reply params for %s: %s",
                    notify_recipe,
                    json.dumps(send_params, ensure_ascii=False, default=str),
                )
                try:
                    run_res = self._invoke_runner(
                        runner,
                        notify_recipe,
                        params=send_params,
                        secret_profile=secret_profile,
                        readable_files=inline_readable or None,
                        allow_default_secret_profile=allow_default_slot,
                    )
                except RecipeValidationError as ve:
                    ve_str = str(ve)
                    if "decision_card" in send_params and "decision_card" in ve_str:
                        logger.info(
                            "Recipe %s rejected decision_card at validation; retrying with fallback_text",
                            notify_recipe,
                        )
                        send_params = self._degrade_decision_card_to_text(send_params)
                        degraded = True
                        degrade_reason = "decision_card_validation_fallback"
                        run_res = self._invoke_runner(
                            runner,
                            notify_recipe,
                            params=send_params,
                            secret_profile=secret_profile,
                            readable_files=inline_readable or None,
                            allow_default_secret_profile=allow_default_slot,
                        )
                    elif any(k in send_params for k in self._FORMATTING_INPUT_KEYS):
                        logger.info(
                            "Recipe %s rejected v4 formatting inputs at validation (%s); retrying with plain text",
                            notify_recipe,
                            ve_str,
                        )
                        for key in self._FORMATTING_INPUT_KEYS:
                            send_params.pop(key, None)
                        if promoted_images:
                            for pimg in promoted_images:
                                remaining_attachments.insert(
                                    0, {"kind": "image", "path": pimg["path"]}
                                )
                            promoted_images.clear()
                        degraded = True
                        degrade_reason = f"formatting_validation_fallback:{ve_str}"
                        run_res = self._invoke_runner(
                            runner,
                            notify_recipe,
                            params=send_params,
                            secret_profile=secret_profile,
                            readable_files=inline_readable or None,
                            allow_default_secret_profile=allow_default_slot,
                        )
                    else:
                        raise
                text_delivered = True
                logger.info("Reply sent via %s for channel %s", notify_recipe, channel)
                external_message_id = self._extract_external_message_id(run_res)
                actual_render_format, degraded, degrade_reason = self._extract_render_telemetry(
                    run_res,
                    send_params=send_params,
                    negotiated_degraded=degraded,
                    negotiated_reason=degrade_reason,
                )
                for pimg in promoted_images:
                    pimg["message_id"] = external_message_id
                    sent_attachments.append(pimg)

                if has_card and external_message_id:
                    proposal_id = str(
                        decision_card.get("proposal_id")
                        or decision_card.get("correlation_id")
                        or ""
                    ).strip()
                    if proposal_id:
                        try:
                            from frago.decision_inbox.service import get_decision_inbox_service

                            get_decision_inbox_service().bind_delivery_result(
                                proposal_id,
                                external_message_id=external_message_id,
                                channel=channel,
                                reply_context=reply_context if isinstance(reply_context, dict) else None,
                            )
                        except Exception:
                            logger.debug(
                                "bind_delivery_result skipped/failed for %s",
                                proposal_id,
                                exc_info=True,
                            )

            # 再逐条发剩余制品附件：单文件受控只读放行 + 暂存目录必清理 + 精准追踪部分失败。
            for att in remaining_attachments:
                kind = str(att.get("kind") or "file").strip() or "file"
                raw_path = str(att.get("path") or "").strip()
                staging_dir: Path | None = None
                try:
                    params, real_file, staging_dir = self._prepare_attachment(att, reply_context)
                    logger.info(
                        "Delivering attachment via %s: %s",
                        notify_recipe,
                        json.dumps(params, ensure_ascii=False, default=str),
                    )
                    att_res = self._invoke_runner(
                        runner,
                        notify_recipe,
                        params=params,
                        secret_profile=secret_profile,
                        readable_files=[real_file],
                        allow_default_secret_profile=allow_default_slot,
                    )
                    sent_attachments.append({
                        "kind": kind,
                        "path": raw_path,
                        "resolved_path": str(real_file),
                        "message_id": self._extract_external_message_id(att_res),
                    })
                except Exception as att_err:
                    logger.warning(
                        "deliver: attachment failed (channel=%s, kind=%s, path=%s): %s",
                        channel, kind, raw_path, att_err,
                    )
                    failed_attachments.append({
                        "kind": kind,
                        "path": raw_path,
                        "error": str(att_err),
                    })
                finally:
                    if staging_dir is not None:
                        shutil.rmtree(staging_dir, ignore_errors=True)

            if attachments:
                logger.info(
                    "deliver: drained %d attachment(s), sent=%d, failed=%d for channel %s",
                    len(attachments), len(sent_attachments), len(failed_attachments), channel,
                )

            # Chat Bubble Mode: interactive decision card ALWAYS anchors LAST (after bubbles & attachments)
            if trailing_decision_anchor is not None:
                dc_merged = (
                    self._merge_reply_context(trailing_decision_anchor, reply_context)
                    if reply_context
                    else dict(trailing_decision_anchor)
                )
                dc_card = dc_merged.get("decision_card")
                if isinstance(dc_card, dict) and not self._recipe_supports_decision_card(runner, notify_recipe):
                    dc_merged = self._degrade_decision_card_to_text(dc_merged)
                    degraded = True
                    degrade_reason = degrade_reason or "recipe_missing_decision_card"
                dc_res = self._invoke_runner(
                    runner,
                    notify_recipe,
                    params=dc_merged,
                    secret_profile=secret_profile,
                    allow_default_secret_profile=allow_default_slot,
                )
                text_delivered = True
                delivered_bubbles += 1
                dc_ext_id = self._extract_external_message_id(dc_res)
                if dc_ext_id:
                    external_message_id = dc_ext_id
                actual_render_format = "decision_card"
                if isinstance(dc_card, dict) and dc_ext_id:
                    proposal_id = str(
                        dc_card.get("proposal_id") or dc_card.get("correlation_id") or ""
                    ).strip()
                    if proposal_id:
                        try:
                            from frago.decision_inbox.service import get_decision_inbox_service

                            get_decision_inbox_service().bind_delivery_result(
                                proposal_id,
                                external_message_id=dc_ext_id,
                                channel=channel,
                                reply_context=reply_context if isinstance(reply_context, dict) else None,
                            )
                        except Exception:
                            logger.debug(
                                "bind_delivery_result skipped/failed for %s",
                                proposal_id,
                                exc_info=True,
                            )

            if failed_attachments:
                parts = [
                    f"附件部分/全部投递失败（成功 {len(sent_attachments)} / 失败 {len(failed_attachments)}，"
                    f"正文{'已送达' if text_delivered else '未送达'}）："
                ]
                for item in failed_attachments:
                    parts.append(f"- [{item['kind']}] {item['path'] or '<empty>'}: {item['error']}")
                err_out: dict[str, Any] = {
                    "status": "error",
                    "error": "\n".join(parts),
                    "text_delivered": text_delivered,
                    "sent_attachments": sent_attachments,
                    "failed_attachments": failed_attachments,
                    "partial_failure": text_delivered or bool(sent_attachments),
                    "actual_render_format": actual_render_format,
                    "degraded": degraded,
                }
                if degrade_reason:
                    err_out["degrade_reason"] = degrade_reason
                if external_message_id:
                    err_out["external_message_id"] = external_message_id
                return err_out

            out: dict[str, Any] = {
                "status": "ok",
                "text_delivered": text_delivered,
                "sent_attachments": sent_attachments,
                "failed_attachments": [],
                "actual_render_format": actual_render_format,
                "degraded": degraded,
            }
            if delivered_bubbles:
                out["delivered_bubbles"] = delivered_bubbles
            if degrade_reason:
                out["degrade_reason"] = degrade_reason
            if external_message_id:
                out["external_message_id"] = external_message_id
            return out

        except Exception as e:
            logger.exception("Failed to send reply for channel %s", channel)
            skipped = [
                {
                    "kind": str(a.get("kind") or "file"),
                    "path": str(a.get("path") or ""),
                    "error": "正文发送失败，未尝试发送附件",
                }
                for a in (attachments or [])
            ]
            return {
                "status": "error",
                "error": str(e),
                "text_delivered": text_delivered,
                "sent_attachments": sent_attachments,
                "failed_attachments": failed_attachments,
                "skipped_attachments": skipped,
                "partial_failure": text_delivered or bool(sent_attachments),
            }

    def reply(
        self,
        task_id: str,  # noqa: ARG002 — legacy signature, task_id no longer board-resolved
        channel: str,
        reply_params: dict[str, Any],
        *,
        msg_id: str = "",  # noqa: ARG002
    ) -> dict[str, Any]:
        """Backward-compatible reply entrypoint → deliver().

        Retained for the server-level online-notification path. reply_context
        must be carried in reply_params (no board fallback in Phase 3).
        """
        reply_context = reply_params.pop("reply_context", None) if isinstance(reply_params, dict) else None
        return self.deliver(channel, reply_params, reply_context=reply_context)
