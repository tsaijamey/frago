"""Primary Agent API endpoints.

CLI chat ingestion endpoint + PA resident-session listing/send for the WebUI
claude-sessions page's "PA" tab (spec: jump straight into whichever conversation
PA is already holding open, instead of re-deriving it from Feishu).
"""

import asyncio
import logging
import re
from uuid import uuid4

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

router = APIRouter()
logger = logging.getLogger(__name__)

_GROUP_NAME_RE = re.compile(r"<group_name>([^<]*)</group_name>")


def _group_name_from_transcript(
    sid: str,
    *,
    agent_kernel: str = "claude",
    cwd: str | None = None,
) -> str | None:
    """Best-effort recovery of a conv's display name from its own transcript."""
    from pathlib import Path

    kernel = (agent_kernel or "claude").strip().lower()
    path: Path | None = None
    if kernel == "claude":
        from frago.session.transcript_completion import locate_transcript

        path = locate_transcript(sid, cwd=cwd or str(Path.home()))
    elif kernel == "coreagent":
        from frago.session import coreagent_store

        path = coreagent_store.find_session_file(sid)
    else:
        from frago.session.adapters.kernel_adapters import get_kernel_session_adapter

        try:
            path = get_kernel_session_adapter(kernel).locate_transcript(sid)
        except Exception:  # noqa: BLE001
            path = None
    if path is None:
        return None
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            content = fh.read()
    except OSError:
        return None
    matches = _GROUP_NAME_RE.findall(content)
    return matches[-1] if matches else None


class ChatRequest(BaseModel):
    prompt: str
    cli_session_id: str


@router.post("/pa/chat")
async def pa_chat(request: ChatRequest) -> dict:
    """Accept a CLI chat message and enqueue for PA."""
    from frago.server.services.primary_agent_service import PrimaryAgentService

    pa = PrimaryAgentService.get_instance()
    if pa._queue_consumer_task is None or pa._queue_consumer_task.done():
        raise HTTPException(503, "PA is not running")

    msg_id = f"cli_{uuid4().hex[:8]}"
    cli_conv_key = f"cli:{request.cli_session_id}" if request.cli_session_id else None
    msg = {
        "type": "user_message",
        "msg_id": msg_id,
        "channel": "cli",
        "channel_message_id": msg_id,
        "prompt": request.prompt,
        "reply_context": {"cli_session_id": request.cli_session_id},
    }
    if cli_conv_key:
        msg["conv_key"] = cli_conv_key
        msg["thread_id"] = cli_conv_key
    await pa.enqueue_message(msg)
    return {"status": "ok", "msg_id": msg_id}


class PaSendRequest(BaseModel):
    conv_key: str
    text: str = ""
    # 可选 base64 图像（data URL 或裸 base64）。落盘后路径拼进 PA 注入的 prompt。
    images: list[str] = []


@router.get("/pa/sessions")
def list_pa_sessions() -> dict:
    """List PA's resident conversations (``primary_agent.warm_convs``, most recent first)."""
    from frago.channel_outbound_guard import (
        derive_channel_and_target_from_conv_key,
        load_channels_from_config,
    )
    from frago.server.services.primary.lifecycle import load_warm_convs
    from frago.server.services.primary_agent_service import CONFIG_FILE, PrimaryAgentService
    from frago.server.services.routing.channel_route_resolver import (
        get_channel_route_resolver,
        session_id_for_conv_kernel,
    )
    from frago.session.search import _resume_command

    pa = PrimaryAgentService.get_instance()
    resolver = get_channel_route_resolver()
    runner = pa._pa_tmux_runner
    known_channels = [
        str(c.get("name") or "").strip()
        for c in load_channels_from_config(config_path=CONFIG_FILE)
        if c.get("name")
    ]
    sessions = []
    for conv_key in load_warm_convs(CONFIG_FILE):
        channel, native_id, _chat_type = derive_channel_and_target_from_conv_key(
            conv_key, known_channels=known_channels
        )
        if not channel and ":" in conv_key:
            channel, _, native_id = conv_key.partition(":")
        reply_ctx = pa._reply_context_cache.get(f"conv:{conv_key}") or {}
        meta = pa._conv_session_meta.get(conv_key)
        if meta is None and runner is not None and hasattr(runner, "session_meta"):
            meta = runner.session_meta(conv_key)
        resolved = resolver.resolve(channel, conv_key, reply_ctx)
        agent_kernel = str((meta or {}).get("agent_kernel") or resolved.agent_kernel)
        cwd = str((meta or {}).get("cwd") or resolved.cwd or "")
        employee_id = (
            (meta or {}).get("employee_id") if meta is not None else resolved.employee_id
        )
        profile_id = (
            (meta or {}).get("profile_id") if meta is not None else resolved.profile_id
        )
        sid = session_id_for_conv_kernel(conv_key, agent_kernel)
        group_name = (
            reply_ctx.get("chat_name")
            or _group_name_from_transcript(sid, agent_kernel=agent_kernel, cwd=cwd or None)
            or native_id
            or conv_key
        )
        sessions.append({
            "conv_key": conv_key,
            "channel": channel,
            "group_name": group_name,
            "sid": sid,
            "agent_kernel": agent_kernel,
            "employee_id": employee_id,
            "profile_id": profile_id or "",
            "cwd": cwd,
            "resume_command": _resume_command(agent_kernel, sid),
        })
    return {"sessions": sessions}


@router.post("/pa/sessions/send")
async def send_pa_session_message(request: PaSendRequest) -> dict:
    """Forward WebUI PA-tab input into PA's own resident session for ``conv_key``."""
    from frago.server.services import coreagent_runner
    from frago.server.services.primary_agent_service import PrimaryAgentService
    from frago.server.services.routing.channel_route_resolver import (
        get_channel_route_resolver,
        session_id_for_conv_kernel,
    )
    from frago.server.services.webui_uploads import (
        ImageUploadError,
        build_prompt_with_images,
        save_uploaded_images,
    )

    if not request.text.strip() and not request.images:
        raise HTTPException(400, "text or images must be provided")

    pa = PrimaryAgentService.get_instance()
    if pa._queue_consumer_task is None or pa._queue_consumer_task.done():
        raise HTTPException(503, "PA is not running")

    def _prepare_pa_send() -> tuple[str, str, str, bool]:
        runner = pa._get_pa_tmux_runner()
        meta = pa._conv_session_meta.get(request.conv_key)
        if meta is None and hasattr(runner, "session_meta"):
            meta = runner.session_meta(request.conv_key)
        if meta and meta.get("agent_kernel"):
            resolved_kernel = str(meta["agent_kernel"])
        else:
            from frago.channel_outbound_guard import (
                derive_channel_and_target_from_conv_key,
                load_channels_from_config,
            )

            known = [
                str(c.get("name") or "").strip()
                for c in load_channels_from_config()
                if c.get("name")
            ]
            channel_prefix, _, _ = (
                derive_channel_and_target_from_conv_key(
                    request.conv_key, known_channels=known
                )
                if ":" in request.conv_key
                else ("", "", "")
            )
            reply_ctx = pa._reply_context_cache.get(f"conv:{request.conv_key}") or {}
            resolved_kernel = (
                get_channel_route_resolver()
                .resolve(channel_prefix, request.conv_key, reply_ctx)
                .agent_kernel
            )

        resolved_sid = session_id_for_conv_kernel(request.conv_key, resolved_kernel)
        image_paths = save_uploaded_images(request.images, resolved_sid)
        built_prompt = build_prompt_with_images(request.text, image_paths)
        warm = runner.session(request.conv_key) is not None or (
            resolved_kernel == "coreagent" and coreagent_runner.running(resolved_sid)
        )
        return resolved_sid, resolved_kernel, built_prompt, warm

    try:
        sid, agent_kernel, prompt, was_warm = await asyncio.to_thread(_prepare_pa_send)
    except ImageUploadError as e:
        raise HTTPException(400, f"image upload failed: {e}") from e

    msg_id = f"webui_{uuid4().hex[:8]}"
    msg = {
        "type": "user_message",
        "msg_id": msg_id,
        "channel": "cli",
        "channel_message_id": msg_id,
        "prompt": prompt,
        "conv_key": request.conv_key,
    }
    await pa.enqueue_message(msg)

    return {
        "sid": sid,
        "agent_kernel": agent_kernel,
        "status": "ready" if was_warm else "activating",
        "msg_id": msg_id,
    }
