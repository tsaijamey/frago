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


@router.post("/card-action")
async def channel_card_action(
    body: ChannelCardActionPayload,
    request: Request,
) -> JSONResponse:
    """接收渠道交互卡片回调，执行幂等落盘、跨端冻结旧卡并异步唤醒会话。"""
    _require_channel_auth(request)
    status_code, result = await handle_card_action(body.model_dump())
    return JSONResponse(status_code=status_code, content=result)
