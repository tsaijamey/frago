"""渠道回调与绑定管理路由（G2 + G3 入口）。"""

from __future__ import annotations

import hmac
import os
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from frago.server.security import _is_proxied, _peer_is_trusted, read_token
from frago.server.services.channel_card_coordinator import handle_card_action
from frago.server.services.routing.channel_route_resolver import (
    ChannelNotFoundError,
    ChannelRouteError,
    get_channel_route_resolver,
)

router = APIRouter(prefix="/channels", tags=["channels"])


class ChannelCardActionPayload(BaseModel):
    """渠道交互卡片回执通用载荷（无飞书私有耦合，兼容各渠道事件映射）。"""

    model_config = ConfigDict(extra="allow")

    channel: str = Field(default="channel", description="渠道名称")
    correlation_id: str | None = Field(default=None, description="单真源 proposal_id")
    proposal_id: str | None = Field(default=None, description="兼容字段：proposal_id")
    idempotency_key: str | None = Field(default=None, description="幂等键")
    operator: dict[str, Any] = Field(default_factory=dict)
    context: dict[str, Any] = Field(default_factory=dict)
    submission: dict[str, Any] = Field(default_factory=dict)


def _extract_presented_token(request: Request) -> str | None:
    auth = request.headers.get("authorization")
    if auth:
        raw = auth.strip()
        if raw.lower().startswith("bearer "):
            return raw[7:].strip()
        return raw
    direct = request.headers.get("x-frago-token")
    if direct:
        return direct.strip()
    return None


def _matches_valid_token(presented: str) -> bool:
    candidates: list[str] = []
    srv_token = read_token()
    if srv_token:
        candidates.append(srv_token)
    bus_token = (os.environ.get("FRAGO_BUS_TOKEN") or "").strip()
    if bus_token and bus_token not in candidates:
        candidates.append(bus_token)
    return any(hmac.compare_digest(presented, cand) for cand in candidates)


def _require_channel_auth(request: Request) -> None:
    """校验渠道入口调用权限：仅放行本机回环或持有有效 ``FRAGO_BUS_TOKEN`` / 服务器 token。"""
    presented = _extract_presented_token(request)
    if presented is not None:
        if not _matches_valid_token(presented):
            raise HTTPException(
                status_code=401,
                detail="unauthorized: invalid channel token",
            )
        return

    zone = getattr(request.state, "frago_zone", None)
    if zone == "token":
        return
    if zone in {"public", "identity"}:
        raise HTTPException(
            status_code=401,
            detail="unauthorized: channel endpoint requires local or token auth",
        )
    if zone == "local":
        return

    # 裸路由挂载测试场景（无 AccessZoneMiddleware）：仍强制校验回环与转发头
    client = request.client
    scope_like = {
        "client": (client.host, client.port) if client else None,
        "headers": [(k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in request.headers.items()],
    }
    if _peer_is_trusted(scope_like) and not _is_proxied(
        {k.lower().encode("latin-1"): v.encode("latin-1") for k, v in request.headers.items()}
    ):
        return

    raise HTTPException(
        status_code=401,
        detail="unauthorized: missing valid channel token or local loopback",
    )


class ChannelBindingsUpdatePayload(BaseModel):
    """渠道默认绑定与会话路由规则更新载荷（G3）。"""

    default_employee_id: str | None = None
    default_agent_kernel: str | None = None
    default_profile_id: str | None = None
    tenant_trust_tier: str | None = None
    tenant_label: str | None = None
    reply_style: str | None = None
    bindings: list[dict[str, Any]] = Field(default_factory=list)


class ChannelReplyPayload(BaseModel):
    """权威外部渠道出站回复载荷（PM-RELEASE-20261230-FEISHU-OUTBOUND-UNIFY-1）。"""

    model_config = ConfigDict(extra="allow")

    text: str = Field(default="", description="回复正文")
    scope: str = Field(default="in_session", description="in_session（当前来源会话）| cross_context（跨会话主动发送）")
    conv_key: str | None = Field(default=None, description="当前会话路由键")
    session_id: str | None = Field(default=None, description="当前会话 ID")
    channel: str | None = Field(default=None, description="目标通道名（跨会话或兼容旧参数时显式提供）")
    chat_id: str | None = Field(default=None, description="目标群/私聊 chat_id（跨会话主动发送时提供）")
    render_mode: str | None = Field(default=None, description="可选渲染模式 auto|text|card|post")
    quote: bool = Field(default=False, description="是否引用当前入站消息")
    legacy_compat: bool = Field(default=False, description="旧版 --channel/--params 兼容调用标志")
    params: dict[str, Any] = Field(default_factory=dict)
    caller_context: dict[str, Any] = Field(default_factory=dict)


@router.post("/reply")
async def channel_reply(
    body: ChannelReplyPayload,
    request: Request,
) -> JSONResponse:
    """服务端权威出站回复端点：统一继承来源上下文、Ring 3 护栏、租户锁死与工作台留痕。"""
    _require_channel_auth(request)
    from frago.server.services.channel_reply_service import handle_channel_reply

    status_code, result = await handle_channel_reply(body.model_dump())
    return JSONResponse(status_code=status_code, content=result)


@router.post("/card-action")
async def channel_card_action(
    body: ChannelCardActionPayload,
    request: Request,
) -> JSONResponse:
    """接收渠道交互卡片回调，执行幂等落盘、跨端冻结旧卡并异步唤醒会话。"""
    _require_channel_auth(request)
    status_code, result = await handle_card_action(body.model_dump())
    return JSONResponse(status_code=status_code, content=result)


@router.get("/{channel_name}/bindings")
def get_channel_bindings(
    channel_name: str,
    request: Request,
) -> JSONResponse:
    """查询指定渠道的默认绑定与路由规则列表。"""
    _require_channel_auth(request)
    resolver = get_channel_route_resolver()
    try:
        data = resolver.get_channel_bindings(channel_name)
    except ChannelNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return JSONResponse(status_code=200, content=data)


@router.put("/{channel_name}/bindings")
def put_channel_bindings(
    channel_name: str,
    body: ChannelBindingsUpdatePayload,
    request: Request,
) -> JSONResponse:
    """强校验并原子更新指定渠道绑定配置，同时立即热重载路由。"""
    _require_channel_auth(request)
    resolver = get_channel_route_resolver()
    try:
        data = resolver.update_channel_bindings(
            channel_name,
            default_employee_id=body.default_employee_id,
            default_agent_kernel=body.default_agent_kernel,
            default_profile_id=body.default_profile_id,
            tenant_trust_tier=body.tenant_trust_tier,
            tenant_label=body.tenant_label,
            reply_style=body.reply_style,
            bindings=body.bindings,
        )
    except ChannelNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ChannelRouteError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return JSONResponse(status_code=200, content=data)
