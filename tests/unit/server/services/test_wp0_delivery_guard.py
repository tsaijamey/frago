"""WP-0 确定性防丢与防串闸门单测（PM-RELEASE-20261224-CHANNEL-ROLLOVER-1）。

严格使用 asyncio.Event 栅栏与虚拟时钟，禁止真实 sleep 凑竞态。
覆盖全部 9 项改造点：
1. Drain-Before-Next-Turn（连发 0.1s 两轮回复均完整投出不覆盖）
2. 投递成功后推进 marker（失败不推进、重入互斥锁防双投、多 session_id 独立）
3. 冷启动单轮合拼（零独立空跑 bootstrap、busy 重试保留 bootstrap、warm 对老会话不发空轮）
4. pa_outbox (conv_key, session_id) 双键隔离 + _conv_route_cache 透传 session_id/employee_id
5. patch_card_for_item 透传 secret_profile + 熔断/启动失败/异常仅发 1 条无黑话克制提示
6. 已预热老会话常规热轮绝不置位 _bootstrapping_convs 或调 _seed_marker
7. busy 原位保序退避不回塞全局队尾 + agy 0.2s 步长 / 8s 上限短稳态等待
8. 每轮冻结不可变 TurnRouteSnapshot 防跨轮错引与串附件
9. channel="cli" 与无外部 reply_context 内部唤醒禁覆写外部 _conv_route_cache
"""

from __future__ import annotations

import asyncio
import dataclasses
import re
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from frago.agent_driver.drivers import agy as agy_driver
from frago.agent_driver.tmux_session import TmuxSendError, TmuxStartupError, TurnResult
from frago.server.services import channel_card_coordinator as coord
from frago.server.services import pa_outbox
from frago.server.services.pa_tmux_runner import PaTmuxRunner
from frago.server.services.primary import delivery as pa_delivery
from frago.server.services.primary import dispatcher as pa_dispatcher
from frago.server.services.primary import watcher as pa_watcher
from frago.server.services.primary_agent_service import PrimaryAgentService

# 04-pm-release-decision.md §1.3 飞书出站硬禁用词清单
FORBIDDEN_OUTBOUND_TOKENS = (
    "agy",
    "codex",
    "opencode",
    "coreagent",
    "session_id",
    "conv_key",
    "generation",
    "#g2",
    "slot_key",
    "rollover_pending",
    "pane is busy",
    "watcher",
    "dispatcher",
    "TmuxSendError",
    "retry=",
    "disp-",
    "frago agent --wait",
    "file://",
    "/Users/",
    ".frago/",
    "主人您好",
    "收到啦～",
    "糟糕",
    "哎呀",
    "大助理已就位",
)


def _assert_clean_notice(text: str) -> None:
    assert text.strip()
    lowered = text.lower()
    for token in FORBIDDEN_OUTBOUND_TOKENS:
        assert token.lower() not in lowered, f"禁用词泄漏: {token!r} in {text!r}"
    assert not re.search(r"traceback \(most recent call last\)", lowered)


def _fresh_pa() -> PrimaryAgentService:
    svc = PrimaryAgentService.__new__(PrimaryAgentService)
    svc.__init__()
    svc._build_bootstrap_prompt = lambda **kw: ("SYS_BOOT", "route")  # type: ignore[method-assign]
    svc._should_rotate = lambda tid=None: False  # type: ignore[method-assign]
    svc._record_warm_conv = lambda tid: None  # type: ignore[method-assign]
    svc._broadcast_pa_event = AsyncMock()  # type: ignore[method-assign]
    svc._warn_bareword_paths = MagicMock()  # type: ignore[method-assign]
    return svc


def _fake_resolved(kernel: str = "agy", employee_id: str | None = "emp-ops") -> SimpleNamespace:
    return SimpleNamespace(
        agent_kernel=kernel,
        cwd="/tmp",
        env={},
        model=None,
        profile_id="",
        kernel_profile_id="",
        employee_id=employee_id,
        fingerprint="fp-wp0",
        skills=[],
        business_context_block="",
    )


def _tc(done: bool, marker: str | None, text: str) -> SimpleNamespace:
    return SimpleNamespace(
        done=done,
        last_uuid=marker,
        final_text=text,
        tool_decision_cards=[],
    )


# ── #1 Drain-Before-Next-Turn + #6 禁常规热轮 _seed_marker ─────────────────


def test_drain_before_next_turn_delivers_both_back_to_back_replies_without_seed_overwrite(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """两消息相隔 0.1s（watcher 全程未单独 tick）：第 1 轮在交棒前同步刷清且热轮禁调 _seed_marker。"""

    async def _run() -> None:
        svc = _fresh_pa()
        conv = "feishu:cli_bot:oc_dm1"
        sid = "sid_gen1"
        state = {"turn": 0, "seed_calls": 0}
        delivered: list[tuple[str, str]] = []
        pool_live = {conv}

        class _WarmPool:
            def has(self, key: str) -> bool:
                return key in pool_live

            def peek(self, key: str) -> Any:
                return SimpleNamespace(
                    session_id=key,
                    native_session_id=sid,
                    is_alive=lambda: True,
                ) if key in pool_live else None

        class _WarmRunner:
            _pool = _WarmPool()

            def session(self, key: str) -> Any:
                return self._pool.peek(key)

            def session_meta(self, key: str) -> dict[str, Any]:
                return {"agent_kernel": "agy", "session_id": sid, "employee_id": "emp-ops"}

            def has_live_session(self, key: str) -> bool:
                return key in pool_live

            def active_session_keys(self) -> list[str]:
                return list(pool_live)

            def run(self, key: str, prompt: str, **kwargs: Any) -> TurnResult:
                assert "on_ready" not in kwargs
                if "关机" in prompt:
                    state["turn"] = 1
                    return TurnResult(text="已关机并复测22端口超时", raw_delta="", status="ok", duration_ms=1)
                state["turn"] = 2
                return TurnResult(text="你好，当前无待办。", raw_delta="", status="ok", duration_ms=1)

        svc._pa_tmux_runner = _WarmRunner()
        svc._conv_session_meta[conv] = {
            "agent_kernel": "agy",
            "session_id": sid,
            "employee_id": "emp-ops",
            "fingerprint": "fp-wp0",
        }
        svc._conv_route_cache[conv] = {
            "channel": "feishu",
            "conv_key": conv,
            "reply_context": {"chat_id": "oc_dm1", "message_id": "om_shutdown"},
            "session_id": sid,
            "employee_id": "emp-ops",
        }

        def _poll(_ck: str, _since: float | None):
            if state["turn"] == 1:
                return 10.0, _tc(True, "agy:1", "已关机并复测22端口超时")
            if state["turn"] == 2:
                return 20.0, _tc(True, "agy:2", "你好，当前无待办。")
            return None, None

        async def _fake_deliver(text: str, route: dict[str, Any]) -> dict[str, Any]:
            delivered.append((text, str(route.get("inbound_msg_id") or "")))
            return {"status": "ok", "advance_marker": True}

        def _spy_seed(_ck: str | None) -> None:
            state["seed_calls"] += 1

        svc._watch_poll = _poll  # type: ignore[method-assign]
        svc._is_truly_idle = lambda _k: True  # type: ignore[method-assign]
        svc.deliver = _fake_deliver  # type: ignore[method-assign]
        svc._seed_marker = _spy_seed  # type: ignore[method-assign]

        # 虚拟时钟：模拟 0.1s 间隔连发但无任何真实 sleep
        virtual_now = [0.0]

        async def _virtual_sleep(delay: float) -> None:
            virtual_now[0] += delay

        monkeypatch.setattr(pa_dispatcher.asyncio, "sleep", _virtual_sleep)
        fake_resolver = SimpleNamespace(resolve=lambda *a, **kw: _fake_resolved("agy"))

        m1 = {
            "type": "user_message",
            "msg_id": "om_shutdown",
            "channel": "feishu",
            "conv_key": conv,
            "prompt": "把 jp 关机",
            "reply_context": {"chat_id": "oc_dm1", "message_id": "om_shutdown"},
        }
        m2 = {
            "type": "user_message",
            "msg_id": "om_hi",
            "channel": "feishu",
            "conv_key": conv,
            "prompt": "hi",
            "reply_context": {"chat_id": "oc_dm1", "message_id": "om_hi"},
        }

        with patch(
            "frago.server.services.routing.channel_route_resolver.get_channel_route_resolver",
            return_value=fake_resolver,
        ):
            # 第 2 条消息在 0.1s 时已进入 route cache，但第 1 条在离开协程前完成 drain
            await pa_dispatcher.dispatch_group_tmux(svc, conv, [m1], "__fallback__", "SYS")
            await _virtual_sleep(0.1)
            await svc.enqueue_message(m2)
            assert conv not in svc._bootstrapping_convs
            await pa_dispatcher.dispatch_group_tmux(svc, conv, [m2], "__fallback__", "SYS")

        assert state["seed_calls"] == 0
        assert conv not in svc._bootstrapping_convs
        assert delivered == [
            ("已关机并复测22端口超时", "om_shutdown"),
            ("你好，当前无待办。", "om_hi"),
        ]
        assert svc._last_delivered_marker[(conv, sid)] == "agy:2"

    asyncio.run(_run())


# ── #2 投递成功后推进 marker + 单对话投递互斥锁 + 多代隔离 ────────────────


def test_marker_advances_only_after_deliver_succeeds_and_is_scoped_by_session_id() -> None:
    async def _run() -> None:
        svc = _fresh_pa()
        conv = "feishu:oc_marker"
        sid_ref = {"sid": "sid_A"}
        svc._conv_route_cache[conv] = {
            "channel": "feishu",
            "conv_key": conv,
            "reply_context": {"chat_id": "oc_marker"},
        }
        svc._pa_tmux_runner = SimpleNamespace(
            active_session_keys=lambda: [conv],
            session_meta=lambda _k: {"agent_kernel": "agy", "session_id": sid_ref["sid"]},
            session=lambda _k: None,
        )
        svc._watch_poll = lambda _ck, _since: (1.0, _tc(True, "agy:1", "终答内容"))  # type: ignore[method-assign]

        outcomes: list[Any] = [
            {"status": "error", "reason": "send_failed", "advance_marker": False},
            RuntimeError("transient socket reset"),
            {"status": "ok", "advance_marker": True},
        ]
        attempts: list[str] = []

        async def _flaky_deliver(text: str, route: dict[str, Any]) -> Any:
            attempts.append(f"{route.get('session_id')}:{text}")
            nxt = outcomes.pop(0)
            if isinstance(nxt, BaseException):
                raise nxt
            return nxt

        svc.deliver = _flaky_deliver  # type: ignore[method-assign]

        # 第 1 次返回 error -> marker 不前进
        assert await pa_watcher.watch_tick(svc, "__fallback__") is None
        assert (conv, "sid_A") not in svc._last_delivered_marker

        # 第 2 次抛异常 -> marker 仍不前进
        await pa_watcher.watch_tick(svc, "__fallback__")
        assert (conv, "sid_A") not in svc._last_delivered_marker

        # 第 3 次成功 -> marker 前进
        await pa_watcher.watch_tick(svc, "__fallback__")
        assert svc._last_delivered_marker[(conv, "sid_A")] == "agy:1"

        # 同一代重跑 -> 去重不重投
        await pa_watcher.watch_tick(svc, "__fallback__")
        assert len(attempts) == 3

        # 切换至新 session_id=sid_B -> 独立 marker 空间，不与 sid_A 混淆
        sid_ref["sid"] = "sid_B"
        outcomes.append({"status": "ok", "advance_marker": True})
        await pa_watcher.watch_tick(svc, "__fallback__")
        assert svc._last_delivered_marker[(conv, "sid_B")] == "agy:1"
        assert len(attempts) == 4

    asyncio.run(_run())


def test_per_conv_delivery_lock_prevents_concurrent_duplicate_delivery() -> None:
    async def _run() -> None:
        svc = _fresh_pa()
        conv = "feishu:oc_lock"
        svc._conv_route_cache[conv] = {
            "channel": "feishu",
            "conv_key": conv,
            "session_id": "sid_1",
            "reply_context": {"chat_id": "oc_lock"},
        }
        svc._watch_poll = lambda _ck, _since: (5.0, _tc(True, "agy:5", "唯一终答"))  # type: ignore[method-assign]

        entered = asyncio.Event()
        release = asyncio.Event()
        delivered: list[str] = []

        async def _gated_deliver(text: str, _route: dict[str, Any]) -> dict[str, Any]:
            entered.set()
            await release.wait()
            delivered.append(text)
            return {"status": "ok", "advance_marker": True}

        svc.deliver = _gated_deliver  # type: ignore[method-assign]

        t1 = asyncio.create_task(pa_watcher.flush_conv_delivery(svc, conv))
        await entered.wait()
        t2 = asyncio.create_task(pa_watcher.flush_conv_delivery(svc, conv))
        await asyncio.sleep(0)
        release.set()
        r1, r2 = await asyncio.gather(t1, t2)

        assert (r1, r2) == (True, False)
        assert delivered == ["唯一终答"]

    asyncio.run(_run())


# ── #3 冷启动单轮合拼 + busy 重试保留 bootstrap + warm() 对老会话零空轮 ────


def test_cold_start_coalesces_single_turn_and_retains_bootstrap_on_busy_retry() -> None:
    calls: list[str] = []

    class _Pool:
        def __init__(self) -> None:
            self.live: set[str] = set()
            self.acquired: list[str] = []

        def has(self, key: str) -> bool:
            return key in self.live

        def peek(self, _key: str) -> Any:
            return None

        def run(self, prompt: str, *, agent_type: str, session_id: str, cwd: str, conv_key: str | None = None):
            calls.append(prompt)
            self.live.add(session_id)
            if len(calls) == 1:
                raise TmuxSendError(session_id, "agy pane busy", error_kind="busy")
            return TurnResult(text="已处理", raw_delta="", status="ok", duration_ms=1)

        def acquire(self, _agent_type: str, session_id: str, _cwd: str, *, conv_key: str | None = None):
            self.acquired.append(session_id)
            self.live.add(session_id)
            return SimpleNamespace(is_alive=lambda: True)

    pool = _Pool()
    runner = PaTmuxRunner(pool=pool, cwd="/tmp", agent_type="codex")  # type: ignore[arg-type]

    # 首次冷启动抛 busy
    with pytest.raises(TmuxSendError) as exc_info:
        runner.run("feishu:oc_cold", "帮我查天气", bootstrap="ROLE_AND_RULES")
    assert exc_info.value.error_kind == "busy"
    assert len(calls) == 1
    assert "ROLE_AND_RULES" in calls[0] and "帮我查天气" in calls[0]
    assert "严禁输出「已就位」" in calls[0]

    # 原位重试时即便 pool.has()==True，仍保留冷启动 bootstrap 合拼不丢失
    res = runner.run("feishu:oc_cold", "帮我查天气", bootstrap="ROLE_AND_RULES")
    assert res.status == "ok"
    assert len(calls) == 2
    assert "ROLE_AND_RULES" in calls[1] and "帮我查天气" in calls[1]

    # 暖态后续轮次不再拼 bootstrap 且不再触发 on_ready
    on_ready_calls: list[str] = []
    runner.run("feishu:oc_cold", "第二句", bootstrap="ROLE_AND_RULES", on_ready=on_ready_calls.append)
    assert len(calls) == 3
    assert calls[2] == "第二句"
    assert on_ready_calls == []


def test_warm_skips_empty_bootstrap_turn_for_existing_session_history(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []
    acquired: list[str] = []

    class _Pool:
        def has(self, _k: str) -> bool:
            return False

        def peek(self, _k: str) -> Any:
            return None

        def run(self, prompt: str, **_kw: Any) -> TurnResult:
            calls.append(prompt)
            return TurnResult(text="大助理已就位", raw_delta="", status="ok", duration_ms=1)

        def acquire(self, _agent_type: str, session_id: str, _cwd: str, **_kw: Any) -> Any:
            acquired.append(session_id)
            return SimpleNamespace(is_alive=lambda: True)

    monkeypatch.setattr(
        PaTmuxRunner,
        "_has_existing_session_history",
        staticmethod(lambda _k, **_kw: True),
    )
    runner = PaTmuxRunner(pool=_Pool(), cwd="/tmp", agent_type="codex")  # type: ignore[arg-type]
    on_ready_calls: list[str] = []

    assert runner.warm("feishu:oc_old", bootstrap="BOOT", on_ready=on_ready_calls.append) is True
    assert acquired == ["feishu:oc_old"]
    assert calls == []
    assert on_ready_calls == ["feishu:oc_old"]


# ── #4 pa_outbox 双键围栏 + 路线字段透传 ───────────────────────────────────


def test_pa_outbox_dual_key_generation_isolation_and_active_legacy_claim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FRAGO_OUTBOX_DIR", str(tmp_path / "outbox"))
    conv = "feishu:oc_gen"
    f_a = tmp_path / "gen_a.md"
    f_b = tmp_path / "gen_b.md"
    f_leg = tmp_path / "legacy.md"
    for f in (f_a, f_b, f_leg):
        f.write_text(f.name, encoding="utf-8")

    pa_outbox.append(conv, files=[str(f_a)], session_id="sid_A")
    pa_outbox.append(conv, files=[str(f_b)], session_id="sid_B")
    pa_outbox.append(conv, files=[str(f_leg)])

    # 旧代非活跃时既不能拿 sid_B，也不能抢走 legacy 附件
    got_a = pa_outbox.drain(conv, session_id="sid_A", active_session_id="sid_B")
    assert [r["path"] for r in got_a] == [str(f_a.resolve())]
    assert len(pa_outbox.peek(conv, session_id="sid_B")) == 1
    assert len(pa_outbox.peek(conv)) == 1

    # 未传 session_id 的旧 drain() 不会误拿 scoped 文件
    assert [r["path"] for r in pa_outbox.peek(conv, session_id="sid_B")] == [str(f_b.resolve())]

    # 当前活跃代 sid_B 认领自己的附件 + 未带 session_id 的 legacy 附件
    got_b = pa_outbox.drain(conv, session_id="sid_B", active_session_id="sid_B")
    assert {r["path"] for r in got_b} == {str(f_b.resolve()), str(f_leg.resolve())}
    assert pa_outbox.drain(conv, session_id="sid_B", active_session_id="sid_B") == []
    assert pa_outbox.drain(conv) == []


def test_delivery_passes_dual_key_session_id_and_employee_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FRAGO_OUTBOX_DIR", str(tmp_path / "outbox"))
    conv = "feishu:oc_route_prop"
    f_a = tmp_path / "a.txt"
    f_b = tmp_path / "b.txt"
    f_a.write_text("a", encoding="utf-8")
    f_b.write_text("b", encoding="utf-8")
    pa_outbox.append(conv, files=[str(f_a)], session_id="sid_A")
    pa_outbox.append(conv, files=[str(f_b)], session_id="sid_B")

    svc = _fresh_pa()
    svc._conv_session_meta[conv] = {
        "agent_kernel": "agy",
        "session_id": "sid_A",
        "employee_id": "emp-1",
    }
    svc._lifecycle = MagicMock()
    svc._lifecycle.deliver.return_value = {"status": "ok"}

    asyncio.run(
        pa_delivery.deliver(
            svc,
            "回复 A",
            {
                "channel": "feishu",
                "conv_key": conv,
                "session_id": "sid_A",
                "employee_id": "emp-1",
                "reply_context": {"chat_id": "oc_route_prop", "message_id": "om_a"},
            },
        )
    )
    sent_atts = svc._lifecycle.deliver.call_args.kwargs["attachments"]
    assert [a["path"] for a in sent_atts] == [str(f_a.resolve())]
    assert [r["path"] for r in pa_outbox.peek(conv, session_id="sid_B")] == [str(f_b.resolve())]


# ── #5 patch_card_for_item 透传 secret_profile + 熔断/失败单次无黑话回执 ────


def test_patch_card_for_item_forwards_secret_profile_from_reply_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: list[dict[str, Any]] = []

    class _SpyRunner:
        def run(self, recipe: str, *, params: dict[str, Any] | None = None, secret_profile: str | None = None):
            captured.append(
                {
                    "recipe": recipe,
                    "params": dict(params or {}),
                    "secret_profile": secret_profile,
                }
            )
            return {"status": "ok", "data": {"patched": True}}

    monkeypatch.setattr("frago.recipes.runner.RecipeRunner", _SpyRunner)
    monkeypatch.setattr(
        "frago.server.services.task_lifecycle.TaskLifecycle._resolve_channel_delivery",
        staticmethod(lambda _ch: ("feishu_send_message", "cfg_default_bot")),
    )

    asyncio.run(
        coord.patch_card_for_item(
            {
                "proposal_id": "dec_1",
                "channel": "feishu:bot2",
                "external_message_id": "om_card_9",
                "title": "确认发布",
                "reply_context": {"chat_id": "oc_1", "secret_profile": "bot2_profile"},
            },
            status="answered",
            summary_text="已确认",
        )
    )
    assert len(captured) == 1
    assert captured[0]["secret_profile"] == "bot2_profile"
    assert "secret_profile" not in captured[0]["params"]

    # 未携带时回退至渠道配置 secret_profile
    asyncio.run(
        coord.patch_card_for_item(
            {
                "proposal_id": "dec_2",
                "channel": "feishu:bot2",
                "external_message_id": "om_card_10",
                "title": "确认发布 2",
                "reply_context": {"chat_id": "oc_1"},
            },
            status="superseded",
            summary_text="已失效",
        )
    )
    assert captured[1]["secret_profile"] == "cfg_default_bot"


@pytest.mark.parametrize(
    "scenario",
    ["startup_failed", "circuit_broken", "turn_failed"],
)
def test_failure_paths_send_exactly_one_clean_restrained_notice(
    monkeypatch: pytest.MonkeyPatch, scenario: str
) -> None:
    async def _run() -> None:
        svc = _fresh_pa()
        tid = f"feishu:oc_{scenario}"
        notices: list[tuple[str, dict[str, Any]]] = []

        async def _spy_deliver(text: str, route: dict[str, Any]) -> dict[str, Any]:
            notices.append((text, route))
            return {"status": "ok", "advance_marker": True}

        svc.deliver = _spy_deliver  # type: ignore[method-assign]
        monkeypatch.setattr(pa_dispatcher.asyncio, "sleep", AsyncMock(return_value=None))
        monkeypatch.setattr("frago.telemetry.trace.trace_entry", lambda **kw: None)

        class _FailRunner:
            def session(self, _k: str) -> Any:
                return None

            def evict(self, _k: str) -> bool:
                return True

            def run(self, _k: str, _p: str, **_kw: Any) -> TurnResult:
                if scenario == "startup_failed":
                    raise TmuxStartupError(tid, "boot err")
                if scenario == "circuit_broken":
                    raise TmuxSendError(tid, "submit unconfirmed", error_kind="submit_unconfirmed")
                return TurnResult(text="Traceback agy /Users/secret", raw_delta="", status="error", duration_ms=1)

        svc._pa_tmux_runner = _FailRunner()
        fake_resolver = SimpleNamespace(resolve=lambda *a, **kw: _fake_resolved("agy"))
        group = [
            {
                "type": "user_message",
                "msg_id": "om_fail_1",
                "channel": "feishu",
                "conv_key": tid,
                "prompt": "执行任务",
                "reply_context": {"chat_id": f"oc_{scenario}", "message_id": "om_fail_1"},
                **(
                    {pa_dispatcher._DISPATCH_RETRY_KEY: pa_dispatcher.MAX_DISPATCH_RETRIES}
                    if scenario == "circuit_broken"
                    else {}
                ),
            }
        ]
        with patch(
            "frago.server.services.routing.channel_route_resolver.get_channel_route_resolver",
            return_value=fake_resolver,
        ):
            await pa_dispatcher.dispatch_group_tmux(svc, tid, group, "__fallback__", "SYS")
            # 二次连续失败受 MAX_REPLY_FAILED_DEPTH=1 约束，不再发第 2 条
            await pa_dispatcher.dispatch_group_tmux(svc, tid, group, "__fallback__", "SYS")

        assert len(notices) == 1
        notice_text, notice_route = notices[0]
        _assert_clean_notice(notice_text)
        assert notice_route["skip_outbox"] is True
        assert notice_route["reply_failed_depth"] == 1

    asyncio.run(_run())


# ── #7 busy 原位保序退避 + agy 0.2s/8s 有界短稳态等待 ──────────────────────


def test_busy_error_waits_in_place_without_requeue_and_preserves_fifo_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _run() -> None:
        svc = _fresh_pa()
        tid = "feishu:oc_fifo"
        execution_order: list[str] = []
        busy_flag = {"first_hit": True}

        class _BusyOnceRunner:
            _pool = SimpleNamespace(has=lambda k: k == tid, peek=lambda _k: None)

            def session(self, _k: str) -> Any:
                return None

            def evict(self, _k: str) -> bool:
                raise AssertionError("瞬时 busy 严禁驱逐健康常驻会话")

            def run(self, _k: str, prompt: str, **_kw: Any) -> TurnResult:
                if "HI_FIRST" in prompt and busy_flag["first_hit"]:
                    busy_flag["first_hit"] = False
                    raise TmuxSendError(tid, "agy pane is busy", error_kind="busy")
                tag = "HI_FIRST" if "HI_FIRST" in prompt else "SHUTDOWN_SECOND"
                execution_order.append(tag)
                return TurnResult(text=tag, raw_delta="", status="ok", duration_ms=1)

        svc._pa_tmux_runner = _BusyOnceRunner()
        svc._is_truly_idle = lambda _k: True  # type: ignore[method-assign]
        svc._watch_poll = lambda _k, _s: (None, None)  # type: ignore[method-assign]
        sleeps: list[float] = []

        async def _virtual_sleep(delay: float) -> None:
            sleeps.append(delay)

        monkeypatch.setattr(pa_dispatcher.asyncio, "sleep", _virtual_sleep)
        fake_resolver = SimpleNamespace(resolve=lambda *a, **kw: _fake_resolved("agy"))

        q: asyncio.Queue[list[dict[str, Any]]] = asyncio.Queue()
        q.put_nowait(
            [{"type": "user_message", "msg_id": "m1", "channel": "feishu", "conv_key": tid, "prompt": "HI_FIRST"}]
        )
        q.put_nowait(
            [{"type": "user_message", "msg_id": "m2", "channel": "feishu", "conv_key": tid, "prompt": "SHUTDOWN_SECOND"}]
        )

        with patch(
            "frago.server.services.routing.channel_route_resolver.get_channel_route_resolver",
            return_value=fake_resolver,
        ):
            g1 = q.get_nowait()
            await pa_dispatcher.dispatch_group_tmux(svc, tid, g1, "__fallback__", "SYS")
            assert svc._message_queue.empty()  # 严禁回塞全局队列
            g2 = q.get_nowait()
            await pa_dispatcher.dispatch_group_tmux(svc, tid, g2, "__fallback__", "SYS")

        assert execution_order == ["HI_FIRST", "SHUTDOWN_SECOND"]
        assert sleeps == [0.5]

    asyncio.run(_run())


def test_agy_and_dispatcher_bounded_idle_settle_wait_0_2s_step_8s_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1) agy.wait_until_pane_not_busy：虚拟时钟验证 0.2s 步长、8.0s 封顶
    now = [0.0]
    sleeps: list[float] = []

    def _clock() -> float:
        return now[0]

    def _sleep(dt: float) -> None:
        sleeps.append(round(dt, 3))
        now[0] += dt

    busy_pane = "Generating...\nesc to cancel\n"
    idle_pane = ">\n? for shortcuts   auto · Gemini\n"

    # 场景 A：第 3 次检查脱离忙态
    panes_a = [busy_pane, busy_pane, idle_pane]
    sess_a = SimpleNamespace(capture_pane=lambda: panes_a.pop(0) if panes_a else idle_pane)
    assert agy_driver.wait_until_pane_not_busy(sess_a, clock=_clock, sleep_fn=_sleep) is True
    assert sleeps == [0.2, 0.2]

    # 场景 B：持续忙态 -> 精确在 8.0s 封顶返回 False
    now[0] = 0.0
    sleeps.clear()
    sess_b = SimpleNamespace(capture_pane=lambda: busy_pane)
    assert agy_driver.wait_until_pane_not_busy(sess_b, clock=_clock, sleep_fn=_sleep) is False
    assert abs(now[0] - 8.0) < 1e-6
    assert all(abs(s - 0.2) < 1e-6 for s in sleeps)

    # 2) dispatcher._settle_terminal_pane_if_busy：即使 probe_harness_idle 短路 done=True 仍等待窗格退出忙态
    async def _run_async_settle() -> None:
        svc = _fresh_pa()
        panes_c = [busy_pane, busy_pane, idle_pane]
        sess_c = SimpleNamespace(
            driver=SimpleNamespace(agent_type="agy", is_busy=agy_driver.is_terminal_busy),
            capture_pane=lambda: panes_c.pop(0) if panes_c else idle_pane,
        )
        svc._pa_tmux_runner = SimpleNamespace(session=lambda _k: sess_c)
        svc._is_truly_idle = lambda _k: True  # type: ignore[method-assign]
        async_sleeps: list[float] = []

        async def _fake_async_sleep(dt: float) -> None:
            async_sleeps.append(round(dt, 3))

        monkeypatch.setattr(pa_dispatcher.asyncio, "sleep", _fake_async_sleep)
        await pa_dispatcher.wait_until_truly_idle(svc, "feishu:oc_settle")
        assert async_sleeps == [0.2, 0.2]

    asyncio.run(_run_async_settle())


# ── #8 每轮冻结不可变 turn_route_snapshot 防跨轮错引 ───────────────────────


def test_turn_route_snapshot_is_immutable_and_prevents_cross_turn_reply_context_bleed() -> None:
    snap = pa_dispatcher.TurnRouteSnapshot.freeze(
        channel="feishu",
        conv_key="feishu:oc_1",
        session_id="sid_1",
        inbound_msg_id="om_hi",
        reply_context={"chat_id": "oc_1", "message_id": "om_hi"},
        employee_id="emp-1",
    )
    with pytest.raises(dataclasses.FrozenInstanceError):
        snap.inbound_msg_id = "om_shutdown"  # type: ignore[misc]
    with pytest.raises(TypeError):
        snap.reply_context["message_id"] = "om_shutdown"

    async def _run() -> None:
        svc = _fresh_pa()
        conv = "feishu:oc_snap"
        sid = "sid_snap"
        in_turn = asyncio.Event()
        finish_turn = threading.Event()
        loop = asyncio.get_running_loop()
        delivered_refs: list[tuple[str, str]] = []

        class _GateRunner:
            _pool = SimpleNamespace(has=lambda k: k == conv, peek=lambda _k: None)

            def session(self, _k: str) -> Any:
                return None

            def session_meta(self, _k: str) -> dict[str, Any]:
                return {"agent_kernel": "agy", "session_id": sid, "employee_id": "emp-1"}

            def has_live_session(self, k: str) -> bool:
                return k == conv

            def active_session_keys(self) -> list[str]:
                return [conv]

            def run(self, _k: str, _p: str, **_kw: Any) -> TurnResult:
                loop.call_soon_threadsafe(in_turn.set)
                assert finish_turn.wait(timeout=5.0)
                return TurnResult(text="hi 答复", raw_delta="", status="ok", duration_ms=1)

        svc._pa_tmux_runner = _GateRunner()
        svc._conv_session_meta[conv] = {
            "agent_kernel": "agy",
            "session_id": sid,
            "employee_id": "emp-1",
            "fingerprint": "fp-wp0",
        }
        svc._conv_route_cache[conv] = {
            "channel": "feishu",
            "conv_key": conv,
            "reply_context": {"chat_id": "oc_snap", "message_id": "om_hi"},
            "session_id": sid,
            "employee_id": "emp-1",
        }
        svc._is_truly_idle = lambda _k: True  # type: ignore[method-assign]
        svc._watch_poll = lambda _k, _s: (10.0, _tc(True, "agy:hi", "hi 答复"))  # type: ignore[method-assign]

        async def _spy_deliver(text: str, route: dict[str, Any]) -> dict[str, Any]:
            delivered_refs.append((text, str((route.get("reply_context") or {}).get("message_id"))))
            return {"status": "ok", "advance_marker": True}

        svc.deliver = _spy_deliver  # type: ignore[method-assign]
        fake_resolver = SimpleNamespace(resolve=lambda *a, **kw: _fake_resolved("agy"))

        m_hi = {
            "type": "user_message",
            "msg_id": "om_hi",
            "channel": "feishu",
            "conv_key": conv,
            "prompt": "hi",
            "reply_context": {"chat_id": "oc_snap", "message_id": "om_hi"},
        }
        m_shutdown = {
            "type": "user_message",
            "msg_id": "om_shutdown",
            "channel": "feishu",
            "conv_key": conv,
            "prompt": "关机",
            "reply_context": {"chat_id": "oc_snap", "message_id": "om_shutdown"},
        }

        with patch(
            "frago.server.services.routing.channel_route_resolver.get_channel_route_resolver",
            return_value=fake_resolver,
        ):
            t = asyncio.create_task(pa_dispatcher.dispatch_group_tmux(svc, conv, [m_hi], "__fallback__", "SYS"))
            await in_turn.wait()
            # 回合进行中入队关机消息，覆盖全局 _conv_route_cache
            await svc.enqueue_message(m_shutdown)
            assert svc._conv_route_cache[conv]["reply_context"]["message_id"] == "om_shutdown"
            # 此时即便 watcher 中途触发，也必须命中冻结快照 om_hi 而非 om_shutdown
            await pa_watcher.watch_tick(svc, "__fallback__")
            finish_turn.set()
            await t

        assert delivered_refs == [("hi 答复", "om_hi")]
        assert conv not in svc._inflight_turn_routes

    asyncio.run(_run())


# ── #9 禁 channel="cli" 与无外部 reply_context 内部唤醒覆写外部路由缓存 ───


def test_cli_and_internal_wakeups_never_overwrite_external_route_cache() -> None:
    async def _run() -> None:
        svc = _fresh_pa()
        conv = "feishu:oc_keep_ext"
        ext_ctx = {"chat_id": "oc_keep_ext", "message_id": "om_ext_1", "secret_profile": "bot_main"}

        await svc.enqueue_message(
            {
                "type": "user_message",
                "msg_id": "om_ext_1",
                "channel": "feishu",
                "conv_key": conv,
                "prompt": "外部提问",
                "reply_context": ext_ctx,
                "session_id": "sid_ext",
                "employee_id": "emp-ext",
            }
        )
        assert svc._conv_route_cache[conv]["channel"] == "feishu"
        assert svc._conv_route_cache[conv]["session_id"] == "sid_ext"
        assert svc._conv_route_cache[conv]["employee_id"] == "emp-ext"

        # 1) WebUI /api/pa/sessions/send 注入 channel="cli"
        await svc.enqueue_message(
            {
                "type": "user_message",
                "msg_id": "webui_1",
                "channel": "cli",
                "conv_key": conv,
                "prompt": "后台插话",
                "reply_context": {"cli_session_id": "sess_cli"},
            }
        )
        # 2) worker_done 空 reply_context
        await svc.enqueue_message(
            {
                "type": "worker_done",
                "conv_key": conv,
                "channel": "feishu",
                "result_summary": "done",
                "reply_context": {},
            }
        )
        # 3) reply_failed 空 reply_context
        await svc.enqueue_message(
            {
                "type": "reply_failed",
                "conv_key": conv,
                "channel": "feishu",
                "error": "timeout",
            }
        )

        assert svc._conv_route_cache[conv] == {
            "channel": "feishu",
            "conv_key": conv,
            "reply_context": ext_ctx,
            "session_id": "sid_ext",
            "employee_id": "emp-ext",
        }
        assert svc._reply_context_cache[f"conv:{conv}"] == ext_ctx

    asyncio.run(_run())
