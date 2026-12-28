"""vibe teaming 的界面接口。

工作台的双列视图靠这几条：左边那列是本机这场会话的记录（走工作台原来那条
``/api/workbench/sessions/<编号>/records``，这里不重复一份），右边那列是对方的，
只能从中继取——所以右边这一半在这里。

**这些接口只服务本机的界面。** 它们落在 token 区（新接口的默认），也就是只有主人
够得着；对方那一侧的人从他自己那台机器上看他自己的界面，两边谁也不通过这台机器
去看对方，都通过中继。

**每一条都把活挪到接单那条线之外去做。**

这不是性能上的讲究，是能不能用的问题。本机这一侧要办的每件事，最后都要去敲中继一次，
而中继常常就住在同一个 frago 里（自己跟自己结 team，或者经 SSH 隧道把服务器那一端
映射到本地——``frago book remote-frago`` 推荐的正是后者）。活写在接单线上，这台服务端
就会在接下这一单之后去等自己回话，而它正忙着等，于是**整个服务端停止响应任何请求**，
直到二十秒后客户端先放弃。

实测过：页面上点一次「发起」，那二十秒里这台 frago 连最普通的接口都不答。命令行不会
这样，因为那是两次各自独立的请求，服务端一次只接一单——所以这个坏法只在界面上出现，
而且看起来像「中继连不上」，与真正的网络故障一个样子。

分层：路由层。
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

logger = logging.getLogger(__name__)

router = APIRouter()


class OpenRequest(BaseModel):
    session_id: str


class JoinRequest(BaseModel):
    code: str
    session_id: str


class SendRequest(BaseModel):
    text: str
    note: str = ""


class RequestRulesBody(BaseModel):
    """本机主人给自己的 agent 定的「队友的请求怎么处理」。

    只读档两种取值，改动档三种。改动档缺省 ``do``——远端对接后默认照做，界面另有红色
    警告；主人随时可以改成 ``ask`` / ``refuse``。
    """

    read: str
    change: str


#: 一次失败属于哪一类。**界面照这个分支，NEVER 去猜那句话里的字眼。**
#:
#: 三类各自的下一步完全不同，所以必须分开：
#:
#: * ``bad_code`` —— 中继不认这个码。它对「打错了」「已作废」「位置被别的机器占了」
#:   回的是**逐字节相同**的一句话，分开说等于给猜码的人一盏指示灯，所以这一层也只给
#:   一个类别，不替它猜是哪一种。人该做的是改那串码。
#: * ``relay_down`` —— 够不着中继。跟码没关系，人该做的是等网络。
#: * ``busy`` —— 被限流挡住。人该做的是等一会儿再来。
#:
#: 从前这里只回一句话，界面要靠在中文里找「限流」「连不上中继」这几个词来分支——
#: 换个说法、翻成别的语言，判读当场失效，而且不报错，只会一律显示成同一种错。
TROUBLE_BAD_CODE = "bad_code"
TROUBLE_RELAY_DOWN = "relay_down"
TROUBLE_BUSY = "busy"


def _classify(err: Exception) -> str:
    """这次失败属于哪一类。

    优先依据结构化异常类型（``RelayNotFound`` / ``RelayUnreachable``）判定，其次退回
    本机抛出文案判定；绝不把网络瞬态故障误标成改码错误。
    """
    from frago.team.relay import RelayNotFound, RelayUnreachable

    said = str(err)
    if "限流" in said:
        return TROUBLE_BUSY
    if isinstance(err, RelayNotFound):
        return TROUBLE_BAD_CODE
    if isinstance(err, RelayUnreachable):
        return TROUBLE_RELAY_DOWN
    if "连不上中继" in said or "看不懂" in said:
        return TROUBLE_RELAY_DOWN
    if "连接码" in said or "协助码" in said or "不可用" in said:
        return TROUBLE_BAD_CODE
    return TROUBLE_RELAY_DOWN


def _refuse(err: Exception) -> HTTPException:
    """把本机这一侧的失败变成界面能照着分支的一份答复。

    都回 400 而不是 500：这些不是这台机器坏了，是中继那边不接受、或者够不着它。
    500 会让界面显示「服务器错误」，而人要看的是「这个码用不了」。

    ``detail`` 仍然是那句话（命令行和日志照旧读它），``trouble`` 是给界面的类别。
    """
    return HTTPException(
        status_code=400,
        detail={"detail": str(err), "trouble": _classify(err)},
    )


@router.get("/assist")
@router.get("/pair")
@router.get("/team")
def read_pair_state() -> dict[str, Any]:
    """本机参加了哪些远程协助 / pair / team、中继配好了没有。不联网。

    界面第一屏就要它，所以它不能去敲中继——中继连不上时这一屏还得画得出来，
    不然人连「中继没配」这件事都看不见。
    """
    from dataclasses import asdict

    from frago.server.services.team_sync_service import TeamSyncService
    from frago.team.state import PUSH_TROUBLE_AFTER_ROUNDS, ensure_member

    with TeamSyncService._sync_lock:
        state = ensure_member()
    pairs_list = [
        {
            "code": one.code,
            "session_id": one.session_id,
            "side": one.side,
            "assist_role": one.assist_role,
            "active": one.active,
            "pushed_seq": one.pushed_seq,
            "relay_health": one.relay_health if one.active else "disconnected",
            "consecutive_not_found": one.consecutive_not_found,
            "next_sync_after": one.next_sync_after,
            # 断一两轮下一轮就补上了，界面不该为它亮提示；过期/失效或连续够了轮数才交出去。
            "push_trouble": (
                one.push_trouble
                if (
                    one.relay_health == "expired_or_invalid"
                    or one.push_fail_rounds >= PUSH_TROUBLE_AFTER_ROUNDS
                )
                else ""
            ),
            "push_trouble_transient": one.push_trouble_transient,
        }
        for one in state.teams.values()
    ]
    return {
        "member": state.member,
        "configured": state.relay.configured(),
        "relay_url": state.relay.url,
        "prefix": state.prefix,
        "interval_seconds": state.interval_seconds,
        "request_rules": asdict(state.request_rules),
        "assists": pairs_list,
        "pairs": pairs_list,
        "teams": pairs_list,
    }


@router.put("/assist/request-rules")
@router.put("/pair/request-rules")
@router.put("/team/request-rules")
def save_request_rules(body: RequestRulesBody) -> dict[str, Any]:
    """改本机「对方可以怎么操作我的 Frago」。不联网，持有同步互斥锁落盘。"""
    from dataclasses import asdict

    from frago.server.services.team_sync_service import TeamSyncService
    from frago.team.state import (
        CHANGE_CHOICES,
        READ_CHOICES,
        RequestRules,
        load_state,
        save_state,
    )

    if body.read not in READ_CHOICES or body.change not in CHANGE_CHOICES:
        raise HTTPException(
            status_code=400,
            detail=(
                f"read 只能是 {'/'.join(READ_CHOICES)}，change 只能是 "
                f"{'/'.join(CHANGE_CHOICES)}；这次给的是 read={body.read!r} change={body.change!r}"
            ),
        )
    with TeamSyncService._sync_lock:
        state = load_state()
        state.request_rules = RequestRules(read=body.read, change=body.change)
        save_state(state)
    TeamSyncService.get_instance().wake_now()
    return {"request_rules": asdict(state.request_rules)}


@router.post("/assist/open")
@router.post("/pair/open")
@router.post("/team/open")
async def open_pair(request: OpenRequest) -> dict[str, Any]:
    """发起一次远程协助（请人帮我操作），返回 10 位协助码。"""
    from frago.server.services.team_sync_service import TeamSyncService
    from frago.team import sync as team_sync
    from frago.team.state import load_state

    def _run() -> Any:
        with TeamSyncService._sync_lock:
            state = load_state()
            return team_sync.open_team(state, request.session_id)

    try:
        binding = await asyncio.to_thread(_run)
    except Exception as err:  # noqa: BLE001
        raise _refuse(err) from err
    TeamSyncService.get_instance().wake_now(binding.code)
    return {
        "code": binding.code,
        "side": binding.side,
        "assist_role": binding.assist_role,
        "relay_health": binding.relay_health,
    }


@router.post("/assist/join")
@router.post("/pair/join")
@router.post("/team/join")
async def join_pair(request: JoinRequest) -> dict[str, Any]:
    """用 10 位协助码加入远程协助（帮对方操作）。"""
    from frago.server.services.team_sync_service import TeamSyncService
    from frago.team import sync as team_sync
    from frago.team.state import load_state

    def _run() -> Any:
        with TeamSyncService._sync_lock:
            state = load_state()
            return team_sync.join_team(state, request.code, request.session_id)

    try:
        binding = await asyncio.to_thread(_run)
    except Exception as err:  # noqa: BLE001
        raise _refuse(err) from err
    TeamSyncService.get_instance().wake_now(binding.code)
    return {
        "code": binding.code,
        "side": binding.side,
        "assist_role": binding.assist_role,
        "relay_health": binding.relay_health,
    }


@router.post("/assist/{code}/leave")
@router.post("/pair/{code}/leave")
@router.post("/team/{code}/leave")
async def leave_pair(code: str) -> dict[str, Any]:
    """立即断开远程协助。本机先在同步锁内落定，再异步通知中继并关闭长连接。"""
    from frago.server.services.team_sync_service import TeamSyncService
    from frago.team import sync as team_sync
    from frago.team.state import load_state

    def _run() -> str:
        with TeamSyncService._sync_lock:
            state = load_state()
            reach = team_sync.leave_team(state, code)
        TeamSyncService.get_instance().close_link(code.strip().upper())
        return reach

    try:
        reach = await asyncio.to_thread(_run)
    except Exception as err:  # noqa: BLE001 — 本机压根没有这个码，才是真失败
        raise _refuse(err) from err
    return {"left": code, "reach": reach}


@router.get("/assist/{code}/status")
@router.get("/pair/{code}/status")
@router.get("/team/{code}/status")
async def pair_status(code: str) -> dict[str, Any]:
    from frago.team import sync as team_sync
    from frago.team.state import load_state

    state = load_state()
    binding = state.teams.get(code.strip().upper())
    try:
        got = await asyncio.to_thread(team_sync.team_status, state, code)
    except Exception as err:  # noqa: BLE001
        raise _refuse(err) from err
    from dataclasses import asdict

    from frago.team.state import RequestRules

    raw = got.pop("peer_rules", None) if isinstance(got, dict) else None
    if isinstance(raw, dict):
        got["peer_rules"] = asdict(RequestRules.from_raw(raw))
    if isinstance(got, dict) and binding is not None:
        got["assist_role"] = binding.assist_role
        got["relay_health"] = "connected" if got.get("exists", True) else "expired_or_invalid"
    return got


@router.get("/assist/{code}/records")
@router.get("/pair/{code}/records")
@router.get("/team/{code}/records")
async def peer_records(code: str, limit: int = 80, after_seq: int | None = None) -> dict[str, Any]:
    """右边那一列：对方会话的记录。"""
    from frago.team import sync as team_sync
    from frago.team.state import load_state

    state = load_state()
    try:
        records = await asyncio.to_thread(
            team_sync.peer_records, state, code, limit, after_seq
        )
    except Exception as err:  # noqa: BLE001
        raise _refuse(err) from err
    return {"records": records}


@router.post("/assist/{code}/send")
@router.post("/pair/{code}/send")
@router.post("/team/{code}/send")
async def send_to_peer(code: str, request: SendRequest) -> dict[str, Any]:
    """往对方的会话投一条操作指令。"""
    from frago.team import sync as team_sync
    from frago.team.state import load_state

    state = load_state()
    try:
        message_id = await asyncio.to_thread(
            team_sync.send_to_peer, state, code, request.text, request.note
        )
    except Exception as err:  # noqa: BLE001
        raise _refuse(err) from err
    return {"sent": True, "message_id": message_id}


@router.get("/assist/{code}/verify")
@router.get("/pair/{code}/verify")
@router.get("/team/{code}/verify")
def verify_message(code: str, message: str) -> dict[str, Any]:
    """核实本机会话里一条自称来自协助对端的发言。**不联网**，查的是本机自己的投递账。"""
    from frago.team import sync as team_sync
    from frago.team.state import load_state

    verdict = team_sync.verify_message(load_state(), code, message)
    return {"genuine": verdict.genuine, "reason": verdict.reason}


# 向下兼容别名，保持原函数名可用，避免破坏测试或外部引用
read_team_state = read_pair_state
open_team = open_pair
join_team = join_pair
leave_team = leave_pair
team_status = pair_status
