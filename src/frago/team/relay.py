"""朝中继发请求。

中继是那台服务器上的 ``vibe_teaming_relay`` 配方，而两台机器都从**同一扇门**进去：
``POST /api/teaming``。那扇门不要求登录、也不要求那台服务器的 token——两个想结对的
人，手里只有一个连接码。

**连接码就是凭证。** 它不是门里的一个参数，它就是那把钥匙：发起方开一个 team，中继
记下这串码，对方拿着它就能接进来。除此之外不需要那台服务器上的任何东西。

进场之后每一侧另领一把只有自己知道的钥匙。连接码要转交给对方，转交途中可能被人看见
（贴在聊天窗口、念给人听）；钥匙不会。于是即使码泄露了，已经坐满的两个位置也顶不掉。

拒绝只有一种回答：码不对、码对但你是第三台机器、动作不在清单上——统统是同一个 404。
分开说等于给猜码的人一盏指示灯。

分层：核心数据层，NEVER import ``server/`` 或 ``cli/``。
"""

from __future__ import annotations

import contextlib
import json
import logging
import random
import threading
import time
from typing import Any

import requests
from requests.adapters import HTTPAdapter

from frago.team.state import Relay

logger = logging.getLogger(__name__)

#: 中继那扇门在服务器上的地址。
DOOR = "/api/teaming"

#: 一次请求等多久。中继只做文件读写，正常在一秒内回来；20 秒是留给网络的。
TIMEOUT_SECONDS = 20

#: 被限流挡住时重试几次、每次退多久。
#:
#: 那扇门在任何验证之前先限流——连接码是唯一凭证，猜是唯一的攻击方式。正常的两侧
#: 每十五秒各敲一次，撞上限流通常是同一台机器上并排开了好几个 team，退一下就过去了。
BUSY_RETRIES = 4
BUSY_BACKOFF = 1.0

#: 瞬态传输故障（SSLEOFError / 连接重置 / 超时 / 502 / 503 / 504）自动退避重试次数与基线延迟。
TRANSIENT_RETRIES = 2
TRANSIENT_BASE_BACKOFF = 0.35
TRANSIENT_HTTP_CODES = frozenset({502, 503, 504})


class RelayError(RuntimeError):
    """朝中继要东西没要到。

    话一律写成人能直接行动的样子。这条错误会出现在 agent 的屏幕上，而 agent 下一步
    做什么全看这句话说了什么。
    """


class RelayUnreachable(RelayError):
    """这一下没够着中继：网络断了、握手被掐了、网关 502/503/504、被限流挡住了。

    跟「够着了、中继说不行」分开，是因为两者对人的意义相反：这一类过一会儿自己就好，
    同步循环十五秒后照样重试，不该惊动人；另一类重试多少遍都是同一句拒绝，得有人管。
    """


class RelayNotFound(RelayError):
    """这个协助码/连接码在中继上已失效或不存在（HTTP 404）。"""


_POOL_LOCK = threading.Lock()
_SHARED_SESSIONS: dict[str, requests.Session] = {}


def _build_session() -> requests.Session:
    session = requests.Session()
    adapter = HTTPAdapter(pool_connections=4, pool_maxsize=8)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    session.headers.update({"User-Agent": "frago-team"})
    return session


def _get_shared_session(base: str) -> requests.Session:
    with _POOL_LOCK:
        session = _SHARED_SESSIONS.get(base)
        if session is None:
            session = _build_session()
            _SHARED_SESSIONS[base] = session
        return session


def _reset_shared_session(base: str, stale: requests.Session) -> requests.Session:
    with _POOL_LOCK:
        current = _SHARED_SESSIONS.get(base)
        if current is stale:
            with contextlib.suppress(Exception):
                stale.close()
            fresh = _build_session()
            _SHARED_SESSIONS[base] = fresh
            return fresh
        if current is None:
            fresh = _build_session()
            _SHARED_SESSIONS[base] = fresh
            return fresh
        return current


def close_shared_sessions() -> None:
    """关闭并清空所有复用连接池（供测试与服务端关停清理使用）。"""
    with _POOL_LOCK:
        for session in _SHARED_SESSIONS.values():
            with contextlib.suppress(Exception):
                session.close()
        _SHARED_SESSIONS.clear()


class RelayClient:
    """一个配好的中继，和一次同步里对它的全部调用。"""

    def __init__(self, relay: Relay, *, session: requests.Session | None = None) -> None:
        if not relay.configured():
            raise RelayError(
                "还没告诉 frago 中继在哪。跑一次："
                "frago assist config --url https://中继服务器"
            )
        self._relay = relay
        self._owns_session = False
        if session is not None:
            self._http = session
            self._shared_base: str | None = None
        else:
            self._shared_base = relay.base()
            self._http = _get_shared_session(self._shared_base)

    def close(self) -> None:
        """若本实例持有独立 Session 则关闭；共享连接池由模块级统一复用管理。"""
        if self._owns_session:
            self._http.close()

    def _recycle_connection(self) -> None:
        """遇到 SSLEOFError 或半开连接重置时刷新连接池，避免下一轮继续复用坏 socket。"""
        if self._shared_base is not None:
            self._http = _reset_shared_session(self._shared_base, self._http)
        elif self._owns_session:
            with contextlib.suppress(Exception):
                self._http.close()
            self._http = _build_session()

    def call(self, action: str, **params: Any) -> dict[str, Any]:
        """敲一次门，同步拿回结果；对瞬态网络/SSL/网关抖动自动带抖动退避重试。"""
        url = f"{self._relay.base()}{DOOR}"
        body = {"action": action, **params}
        busy_attempts = 0
        transient_attempts = 0

        while True:
            try:
                reply = self._http.post(url, json=body, timeout=TIMEOUT_SECONDS)
            except requests.RequestException as err:
                if transient_attempts < TRANSIENT_RETRIES:
                    transient_attempts += 1
                    self._recycle_connection()
                    backoff = TRANSIENT_BASE_BACKOFF * (2 ** (transient_attempts - 1))
                    time.sleep(backoff + random.uniform(0.0, 0.15))
                    continue
                raise RelayUnreachable(f"连不上中继 {self._relay.base()}：{err}") from err

            if reply.status_code == 429:
                if busy_attempts < BUSY_RETRIES:
                    busy_attempts += 1
                    time.sleep(BUSY_BACKOFF)
                    continue
                raise RelayUnreachable(
                    f"中继一直在限流，{action} 发不进去。"
                    f"要么这台机器敲得太密，要么那边正在被人猛试协助码"
                )

            if reply.status_code in TRANSIENT_HTTP_CODES:
                if transient_attempts < TRANSIENT_RETRIES:
                    transient_attempts += 1
                    self._recycle_connection()
                    backoff = TRANSIENT_BASE_BACKOFF * (2 ** (transient_attempts - 1))
                    time.sleep(backoff + random.uniform(0.0, 0.15))
                    continue
                raise RelayUnreachable(
                    f"连不上中继 {self._relay.base()}：网关临时故障（HTTP {reply.status_code}），将自动重试"
                )

            return self._unwrap(reply, action)

    @staticmethod
    def _unwrap(reply: requests.Response, action: str) -> dict[str, Any]:
        try:
            payload = reply.json()
        except (ValueError, json.JSONDecodeError):
            payload = None

        if reply.status_code == 404:
            # 这一句要照着中继的口径说：它对「码不对」和「你是第三台机器」回的是
            # 同一个答案，本机这边也不许替它猜是哪一种——猜了就等于把那盏指示灯
            # 自己点上。
            raise RelayNotFound(
                "这个连接码在中继上不可用。它可能打错了、已经作废了，"
                "或者两个位置已经被别的两台机器占着——中继不区分这几种，"
                "免得有人靠试错筛出活的连接码"
            )
        if reply.status_code == 429:
            raise RelayUnreachable("中继在限流，等一会儿再来")
        if reply.status_code in TRANSIENT_HTTP_CODES:
            raise RelayUnreachable(
                f"连不上中继：网关临时故障（HTTP {reply.status_code}），将自动重试"
            )
        if reply.status_code >= 400:
            detail = ""
            if isinstance(payload, dict):
                detail = str(payload.get("detail") or payload.get("error") or "")
            raise RelayError(
                f"中继拒绝了 {action}（HTTP {reply.status_code}）"
                + (f"：{detail}" if detail else "")
            )
        if not isinstance(payload, dict):
            raise RelayError(f"中继对 {action} 的回答看不懂：{payload!r}")
        if payload.get("refused"):
            raise RelayNotFound(str(payload["refused"]))
        return payload
