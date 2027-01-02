"""PM-RELEASE-20261229-FEISHU-DECISION-CARD-E2E-2 全链路回归与硬断言测试集。

覆盖范围（对齐 00/02/03/04 架构提案与 PM 批复条款）：
1. 缺口一：五内核（claude / coreagent / agy 含 truncated_fields 回读 transcript_full.jsonl 与损坏降级 /
   codex / opencode 三套 schema）工具决策卡统一提取、防误报白名单、多卡取末条及 watcher 透传；
2. 缺口二：WebUI 会话页 send_to_session / interrupt_and_send_to_session 联动冻结飞书旧卡
   （【answer】点卡 -> 绿卡、自由编辑失配/普通续聊 -> 灰卡、飞书回调零二次 patch、纯 WebUI 零开销、
   decisions.py session:{sid} 反查 conv_key 与 snooze/cancel-auto-select API）；
3. 缺口三：飞书决策卡满宽布局与方案 3A 窄屏防截断（frago.json 双向等价、wide_screen_mode/width_mode/
   button.width、三档前缀、KEY==label 去重、32 显示单位收敛、text-answer 完整 suggestion_text、下拉项去方括号、
   冻结卡抬头恒为状态结论且原问题下沉首行、零 WebUI/【answer】/open_id）；
4. 缺口四 & 双冻结卡构建器收口（含 PM 04 第 V.4 节全部 5 条硬断言）：
   ① 倒计时自动选绝不签发 HumanDecisionReceipt（receipt is None，principal_kind="system_auto_select"，唤醒词明示非人类确认）；
   ② 任一不可逆选项配 --auto-select-after 同时被 frago app ask CLI 与 DecisionInboxService 双层拒绝；
   ③ snooze -> unsnooze / undo 后 auto_select_state 保持 cancelled 永不复活；
   ④ 纯 WebUI 会话（无可见倒计时表面）绝不静默布防倒计时；
   ⑤ 飞书点击 cancel_auto_select 返回 status="pending" + 活跃 card_override 绝不误冻卡片，
      且四类终态冻结卡在 patch_card 与 card_override 之间 JSON 字节级一致；
   + 阶梯刷新（60/30/10 及 >300s 追加 300/180、10s 最小间隔、非致命跳过）、
   + 60s 离线宽限窗（<=60s 触发，>60s 退让为 cancelled + pending + 离线提示）、
   + 毫秒并发竞争 CAS 仅一方胜出零双发唤醒、
   + 全局配置 config.json -> decision_auto_select 默认关闭与开启生效。
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from click.testing import CliRunner
from fastapi.testclient import TestClient

from frago.cli.ask_commands import ask_group
from frago.decision_inbox import (
    DecisionInboxService,
    DecisionInboxStore,
    InvalidDecisionTransitionError,
    build_outbound_decision_card,
    extract_tool_decision_card_if_valid,
    is_frago_ask_command,
    parse_human_answer_text,
)
from frago.decision_inbox.feishu_card_builder import (
    build_decision_card_2_0,
    build_frozen_card_2_0,
    build_frozen_card_from_item,
    display_units,
    load_feishu_decision_card_limits,
)
from frago.ontology import project_decision_inbox_item_dict
from frago.server.app import create_app
from frago.server.services import channel_card_coordinator as coord
from frago.session.adapters.kernel_adapters import (
    AgySessionAdapter,
    CodexSessionAdapter,
    TurnCompletionVerdict,
)
from frago.session.agy_store import latest_turn as agy_latest_turn
from frago.session.codex_store import latest_turn_from_path as codex_latest_turn_from_path
from frago.session.opencode_store import latest_turn as opencode_latest_turn
from frago.session.transcript_completion import evaluate_records


def _load_recipe_module(rel_path: str, module_name: str):
    """在不污染 __pycache__ 且不执行 Recipe.main() 的前提下加载随包飞书配方模块。"""
    import types
    from unittest.mock import patch

    repo_root = Path(__file__).resolve().parents[3]
    runtime_str = str(repo_root / "src" / "frago" / "recipes" / "runtime")
    added = False
    if runtime_str not in sys.path:
        sys.path.insert(0, runtime_str)
        added = True
    prev_dont_write = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    recipe_path = repo_root / rel_path
    try:
        import frago_recipe

        mod = types.ModuleType(module_name)
        mod.__file__ = str(recipe_path)
        code = compile(recipe_path.read_text(encoding="utf-8"), str(recipe_path), "exec")
        with patch.object(frago_recipe.Recipe, "main", classmethod(lambda cls, argv=None: None)):
            exec(code, mod.__dict__)  # noqa: S102
        return mod
    finally:
        sys.dont_write_bytecode = prev_dont_write
        if added and runtime_str in sys.path:
            sys.path.remove(runtime_str)


def _make_ask_json(
    question: str = "是否按推荐方案继续？",
    *,
    card_type: str = "single-choice",
    options: list[dict[str, Any]] | None = None,
    auto_select_after: int | None = None,
    auto_select_disabled: bool = False,
) -> str:
    data: dict[str, Any] = {
        "type": card_type,
        "question": question,
        "why": "需要你拍板决定下一步路线。",
        "options": options
        or [
            {"key": "A", "label": "按推荐继续", "effect": "先跑灰度验证", "recommended": True, "reversible": True},
            {"key": "B", "label": "暂缓推进", "effect": "维持现状观察", "reversible": True},
        ],
    }
    if auto_select_after is not None:
        data["auto_select_after"] = auto_select_after
    if auto_select_disabled:
        data["auto_select_disabled"] = True
    return json.dumps(
        {
            "frago_ui_component": "decision-card",
            "component_type": card_type,
            "data": data,
        },
        ensure_ascii=False,
    )


def _seed_feishu_card(
    svc: DecisionInboxService,
    *,
    conv_key: str = "feishu:oc_e2e_1",
    session_id: str | None = "sess_e2e_1",
    external_message_id: str | None = "om_e2e_1",
    question: str = "接下来按哪个策略执行？",
    action_type: str = "single-choice",
    options: list[dict[str, Any]] | None = None,
    recommended: str | None = "A",
    auto_select_after: int | None = None,
    auto_select_disabled: bool = False,
    now: float | None = None,
    turn_marker: str | None = None,
) -> dict[str, Any]:
    opts = (
        options
        if options is not None
        else [
            {"key": "A", "label": "按推荐继续", "effect": "仅修改隔离分支，可随时回滚", "recommended": True, "reversible": True},
            {"key": "B", "label": "暂缓推进", "effect": "保持现状不动", "reversible": True},
        ]
    )
    card: dict[str, Any] = {
        "action_type": action_type,
        "question": question,
        "why": "需要确认执行方向",
        "options": opts,
        "recommended": recommended if opts else None,
    }
    if auto_select_after is not None:
        card["auto_select_after"] = auto_select_after
    if auto_select_disabled:
        card["auto_select_disabled"] = True
    item = svc.register_channel_card(
        card=card,
        conv_key=conv_key,
        channel="feishu",
        turn_marker=turn_marker or f"m_{time.time_ns()}",
        reply_context={
            "channel": "feishu",
            "chat_type": "p2p",
            "chat_id": "oc_e2e_1",
            "open_id": "ou_owner_e2e",
            "sender_id": "ou_owner_e2e",
        },
        session_id=session_id,
        now=now,
    )
    if external_message_id:
        bound = svc.bind_delivery_result(
            item["proposal_id"],
            external_message_id=external_message_id,
            channel="feishu",
        )
        assert bound is not None
        item = bound
    return item


# ============================================================================
# 1. 缺口一：五内核工具决策卡补提 + 防误报白名单 + watcher 透传
# ============================================================================


class TestGap1FiveKernelToolDecisionCardExtraction:
    """五内核统一提取 frago (app )?ask 工具决策卡与防误报校验。"""

    def test_anti_false_positive_command_allowlist(self) -> None:
        ask_json = _make_ask_json("真实决策问句")

        # 合法调用应命中
        assert is_frago_ask_command("Bash", {"command": "frago app ask --question '选A还是B' --opt A:甲:效果"}) is True
        assert is_frago_ask_command("run_command", {"CommandLine": "cd /repo && uv run frago ask --question q"}) is True
        assert is_frago_ask_command("exec_command", {"cmd": "/opt/bin/frago app ask --question q"}) is True
        assert extract_tool_decision_card_if_valid(
            "Bash", {"command": "frago app ask --question q"}, ask_json
        ) is not None

        # 只读排查/帮助/非 shell 工具/is_error 一律拦截
        for tool_name, args in (
            ("Bash", {"command": "cat src/frago/cli/ask_commands.py"}),
            ("Bash", {"command": "grep -n frago_ui_component src/"}),
            ("Bash", {"command": "rg 'frago app ask' tests/"}),
            ("Bash", {"command": f"echo '{ask_json}'"}),
            ("Bash", {"command": "frago app ask --help"}),
            ("Bash", {"command": "frago ask -h"}),
            ("Bash", {"command": "python3 -c \"print('frago app ask')\""}),
            ("Bash", {"command": ""}),
            ("Read", {"file_path": "/repo/ask_commands.py"}),
            ("Grep", {"pattern": "frago_ui_component"}),
        ):
            assert (
                extract_tool_decision_card_if_valid(tool_name, args, ask_json) is None
            ), f"Should reject false-positive {tool_name} {args}"

        # is_error=True 必须拒绝
        assert (
            extract_tool_decision_card_if_valid(
                "Bash",
                {"command": "frago app ask --question q"},
                ask_json,
                is_error=True,
            )
            is None
        )

    def test_claude_and_coreagent_pair_tool_use_and_pick_last_card(self) -> None:
        card1 = _make_ask_json("第一张旧卡")
        card2 = _make_ask_json("第二张最新卡", auto_select_after=180)
        records = [
            {"type": "user", "message": {"role": "user", "content": "请帮我检查并请示"}},
            {
                "type": "assistant",
                "requestId": "req-1",
                "uuid": "u-1",
                "message": {
                    "stop_reason": "tool_use",
                    "content": [
                        {"type": "tool_use", "id": "tu_cat", "name": "Bash", "input": {"command": "cat ask.json"}},
                        {"type": "tool_use", "id": "tu_ask1", "name": "Bash", "input": {"command": "frago app ask --question q1"}},
                        {"type": "tool_use", "id": "tu_ask2", "name": "Bash", "input": {"command": "frago app ask --question q2 --auto-select-after 180"}},
                    ],
                },
            },
            {
                "type": "user",
                "message": {
                    "role": "user",
                    "content": [
                        {"type": "tool_result", "tool_use_id": "tu_cat", "content": _make_ask_json("cat误报")},
                        {"type": "tool_result", "tool_use_id": "tu_ask1", "content": card1},
                        {"type": "tool_result", "tool_use_id": "tu_ask2", "content": card2},
                    ],
                },
            },
            {
                "type": "assistant",
                "requestId": "req-2",
                "uuid": "u-2",
                "message": {"stop_reason": "end_turn", "content": [{"type": "text", "text": "请选择方案。"}]},
            },
        ]
        tc = evaluate_records(records)
        assert tc.done is True
        assert [c["question"] for c in tc.tool_decision_cards] == ["第一张旧卡", "第二张最新卡"]
        assert tc.tool_decision_cards[-1]["auto_select_after"] == 180

    def test_agy_normal_and_truncated_full_jsonl_fallback_and_corrupt_graceful(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from frago.session import agy_store

        monkeypatch.setenv("FRAGO_AGY_APP_DIR", str(tmp_path))
        agy_store.clear_poll_caches()

        # Case 1: 紧凑版未截断直接提取 + cat 误报过滤
        sid1 = "agy-conv-normal"
        logs1 = tmp_path / "brain" / sid1 / ".system_generated" / "logs"
        logs1.mkdir(parents=True)
        ask_json = _make_ask_json("Agy 直出卡")
        (logs1 / "transcript.jsonl").write_text(
            "\n".join(
                [
                    json.dumps({"step_index": 1, "type": "USER_INPUT", "content": "帮我决策"}, ensure_ascii=False),
                    json.dumps(
                        {
                            "step_index": 2,
                            "type": "PLANNER_RESPONSE",
                            "tool_calls": [
                                {"id": "c_cat", "name": "run_command", "arguments": {"CommandLine": "cat foo.json"}},
                                {"id": "c_ask", "name": "run_command", "arguments": {"CommandLine": "frago app ask single-choice -q q"}},
                            ],
                        },
                        ensure_ascii=False,
                    ),
                    json.dumps(
                        {
                            "step_index": 3,
                            "type": "RUN_COMMAND",
                            "status": "DONE",
                            "tool_call_id": "c_cat",
                            "content": _make_ask_json("不应提取"),
                        },
                        ensure_ascii=False,
                    ),
                    json.dumps(
                        {
                            "step_index": 4,
                            "type": "RUN_COMMAND",
                            "status": "DONE",
                            "tool_call_id": "c_ask",
                            "content": ask_json,
                        },
                        ensure_ascii=False,
                    ),
                    json.dumps(
                        {"step_index": 5, "type": "PLANNER_RESPONSE", "content": "请点击选择。"},
                        ensure_ascii=False,
                    ),
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        t1 = agy_latest_turn(sid1)
        assert t1 is not None
        assert len(t1.tool_decision_cards) == 1
        assert t1.tool_decision_cards[0]["question"] == "Agy 直出卡"

        # Case 2: 紧凑版触发 truncated_fields=["content"]，安全按 step_index 回读 transcript_full.jsonl
        sid2 = "agy-conv-truncated"
        logs2 = tmp_path / "brain" / sid2 / ".system_generated" / "logs"
        logs2.mkdir(parents=True)
        full_ask_json = _make_ask_json("Agy 截断回读卡")
        compact_lines = [
            json.dumps({"step_index": 1, "type": "USER_INPUT", "content": "请示"}, ensure_ascii=False),
            json.dumps(
                {
                    "step_index": 2,
                    "type": "PLANNER_RESPONSE",
                    "tool_calls": [
                        {"id": "c_big", "name": "run_command", "arguments": {"CommandLine": "frago app ask single-choice -q big"}},
                    ],
                },
                ensure_ascii=False,
            ),
            json.dumps(
                {
                    "step_index": 3,
                    "type": "RUN_COMMAND",
                    "status": "DONE",
                    "tool_call_id": "c_big",
                    "content": '{"frago_ui_component": "decision-card", "truncated...',
                    "truncated_fields": ["content"],
                },
                ensure_ascii=False,
            ),
            json.dumps({"step_index": 4, "type": "PLANNER_RESPONSE", "content": "请确认。"}, ensure_ascii=False),
        ]
        full_lines = [
            compact_lines[0],
            compact_lines[1],
            json.dumps(
                {
                    "step_index": 3,
                    "type": "RUN_COMMAND",
                    "status": "DONE",
                    "tool_call_id": "c_big",
                    "content": full_ask_json,
                },
                ensure_ascii=False,
            ),
            compact_lines[3],
        ]
        (logs2 / "transcript.jsonl").write_text("\n".join(compact_lines) + "\n", encoding="utf-8")
        (logs2 / "transcript_full.jsonl").write_text("\n".join(full_lines) + "\n", encoding="utf-8")
        t2 = agy_latest_turn(sid2)
        assert t2 is not None
        assert len(t2.tool_decision_cards) == 1
        assert t2.tool_decision_cards[0]["question"] == "Agy 截断回读卡"

        # Case 3: transcript_full.jsonl 损坏时优雅降级不抛异常
        (logs2 / "transcript_full.jsonl").write_text("{bad json\n", encoding="utf-8")
        agy_store.clear_poll_caches()
        t3 = agy_latest_turn(sid2)
        assert t3 is not None
        assert t3.tool_decision_cards == ()

        # AgySessionAdapter 透传 tool_decision_cards
        verdict = AgySessionAdapter().probe_turn_completion(sid1)
        assert verdict.done is True
        assert len(verdict.tool_decision_cards) == 1
        assert verdict.tool_decision_cards[0]["question"] == "Agy 直出卡"

    def test_agy_new_tool_result_and_generic_without_call_id_and_anti_false_positive(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from frago.session import agy_store

        monkeypatch.setenv("FRAGO_AGY_APP_DIR", str(tmp_path))
        agy_store.clear_poll_caches()

        # 确认 manage_task 不会被子串 "ask" 误判为 ask 工具
        assert is_frago_ask_command("manage_task", {"Action": "status", "TaskId": "t-1"}) is False
        assert is_frago_ask_command("frago_ask", {"question": "选A还是B"}) is True

        # Case 1: 新版 agy 将命令结果步记为 TOOL_RESULT 且无 tool_call_id / call_id
        sid_tr = "agy-conv-tool-result-no-id"
        logs_tr = tmp_path / "brain" / sid_tr / ".system_generated" / "logs"
        logs_tr.mkdir(parents=True)
        (logs_tr / "transcript_full.jsonl").write_text(
            "\n".join(
                [
                    json.dumps({"step_index": 1, "type": "USER_INPUT", "content": "请发决策卡"}, ensure_ascii=False),
                    json.dumps(
                        {
                            "step_index": 2,
                            "type": "PLANNER_RESPONSE",
                            "tool_calls": [
                                {"name": "read_file", "args": {"Path": "/repo/card_parser.py"}},
                                {"name": "run_command", "args": {"CommandLine": "frago app ask single-choice -q '新版TOOL_RESULT卡'"}},
                            ],
                        },
                        ensure_ascii=False,
                    ),
                    json.dumps(
                        {
                            "step_index": 3,
                            "type": "TOOL_RESULT",
                            "status": "DONE",
                            "content": f"源码示例不应误抽: {_make_ask_json('源码示例误报')}",
                        },
                        ensure_ascii=False,
                    ),
                    json.dumps(
                        {
                            "step_index": 4,
                            "type": "TOOL_RESULT",
                            "status": "DONE",
                            "content": _make_ask_json("新版TOOL_RESULT卡"),
                        },
                        ensure_ascii=False,
                    ),
                    json.dumps(
                        {"step_index": 5, "type": "PLANNER_RESPONSE", "content": "请拍板。"},
                        ensure_ascii=False,
                    ),
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        t_tr = agy_latest_turn(sid_tr)
        assert t_tr is not None
        assert len(t_tr.tool_decision_cards) == 1
        assert t_tr.tool_decision_cards[0]["question"] == "新版TOOL_RESULT卡"

        # Case 2: 真实新版 agy GENERIC 并发乱序 + manage_task 混排 + 非零退出码拦截 + 截断回读
        sid_gen = "agy-conv-generic-parallel"
        logs_gen = tmp_path / "brain" / sid_gen / ".system_generated" / "logs"
        logs_gen.mkdir(parents=True)
        # 2a) 报错退出 (exit_code=1 与 Command exited with code 1.) + 非 ask cat 命令均不得误抽
        # 2b) [read_file, manage_task, run_command(ask)] 并发乱序：run_command 先完成带 exit_code=0
        compact_gen = [
            json.dumps({"step_index": 1, "type": "USER_INPUT", "content": "并发多工具请示"}, ensure_ascii=False),
            json.dumps(
                {
                    "step_index": 2,
                    "type": "PLANNER_RESPONSE",
                    "tool_calls": [
                        {"name": "run_command", "args": {"CommandLine": "cat sample_card.json"}},
                        {"name": "run_command", "args": {"CommandLine": "frago app ask single-choice --bad-flag"}},
                        {"name": "run_command", "args": {"CommandLine": "frago app ask single-choice --bad-flag-2"}},
                    ],
                },
                ensure_ascii=False,
            ),
            json.dumps(
                {
                    "step_index": 3,
                    "type": "GENERIC",
                    "status": "DONE",
                    "exit_code": 0,
                    "content": f"Command exited with code 0.\n\nCommand output:\n{_make_ask_json('cat误报')}",
                },
                ensure_ascii=False,
            ),
            json.dumps(
                {
                    "step_index": 4,
                    "type": "GENERIC",
                    "status": "DONE",
                    "exit_code": 1,
                    "content": f"Command exited with code 1.\n\nCommand output:\n{_make_ask_json('exit1误报')}",
                },
                ensure_ascii=False,
            ),
            json.dumps(
                {
                    "step_index": 5,
                    "type": "GENERIC",
                    "status": "DONE",
                    "content": f"Created At: 2027-01-02\nCommand exited with code 2.\n\nCommand output:\n{_make_ask_json('textExit2误报')}",
                },
                ensure_ascii=False,
            ),
            json.dumps(
                {
                    "step_index": 6,
                    "type": "PLANNER_RESPONSE",
                    "tool_calls": [
                        {"name": "read_file", "args": {"Path": "/repo/src/card_parser.py"}},
                        {"name": "manage_task", "args": {"Action": "status", "TaskId": "t-1"}},
                        {"name": "run_command", "args": {"CommandLine": "frago app ask single-choice -q 'GENERIC乱序回读卡'"}},
                    ],
                },
                ensure_ascii=False,
            ),
            # run_command 乱序先结束，且在 compact transcript.jsonl 中被截断
            json.dumps(
                {
                    "step_index": 7,
                    "type": "GENERIC",
                    "status": "DONE",
                    "exit_code": 0,
                    "content": 'Command exited with code 0.\n\nCommand output:\n{"frago_ui_component": "decision-card", "trunc...',
                    "truncated_fields": ["content"],
                },
                ensure_ascii=False,
            ),
            json.dumps(
                {
                    "step_index": 8,
                    "type": "GENERIC",
                    "status": "DONE",
                    "content": f"Showing lines 1-50\n{_make_ask_json('读源码误报')}",
                },
                ensure_ascii=False,
            ),
            json.dumps(
                {
                    "step_index": 9,
                    "type": "GENERIC",
                    "status": "DONE",
                    "content": "Task: t-1\nStatus: DONE",
                },
                ensure_ascii=False,
            ),
            json.dumps({"step_index": 10, "type": "PLANNER_RESPONSE", "content": "请确认方案。"}, ensure_ascii=False),
        ]
        full_gen = list(compact_gen)
        full_gen[6] = json.dumps(
            {
                "step_index": 7,
                "type": "GENERIC",
                "status": "DONE",
                "exit_code": 0,
                "content": f"Command exited with code 0.\n\nCommand output:\n{_make_ask_json('GENERIC乱序回读卡')}",
            },
            ensure_ascii=False,
        )
        (logs_gen / "transcript.jsonl").write_text("\n".join(compact_gen) + "\n", encoding="utf-8")
        (logs_gen / "transcript_full.jsonl").write_text("\n".join(full_gen) + "\n", encoding="utf-8")

        t_gen = agy_latest_turn(sid_gen)
        assert t_gen is not None
        assert [c["question"] for c in t_gen.tool_decision_cards] == ["GENERIC乱序回读卡"]

        # 仅保留 transcript.jsonl 时（仍走 truncated_fields 回读 full）也正常提取
        agy_store.clear_poll_caches()
        t_gen_compact = agy_latest_turn(sid_gen)
        assert t_gen_compact is not None
        assert [c["question"] for c in t_gen_compact.tool_decision_cards] == ["GENERIC乱序回读卡"]

    def test_codex_store_and_adapter_extract_tool_decision_cards(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ask_json = _make_ask_json("Codex 工具卡")
        rollout = tmp_path / "rollout-codex-1.jsonl"
        rollout.write_text(
            "\n".join(
                [
                    json.dumps({"type": "event_msg", "payload": {"type": "task_started", "turn_id": "t-1"}}),
                    json.dumps(
                        {
                            "type": "response_item",
                            "payload": {
                                "type": "function_call",
                                "call_id": "fc_cat",
                                "name": "exec_command",
                                "arguments": json.dumps({"cmd": "cat sample.json"}),
                            },
                        }
                    ),
                    json.dumps(
                        {
                            "type": "response_item",
                            "payload": {"type": "function_call_output", "call_id": "fc_cat", "output": _make_ask_json("误报")},
                        }
                    ),
                    json.dumps(
                        {
                            "type": "response_item",
                            "payload": {
                                "type": "function_call",
                                "call_id": "fc_ask",
                                "name": "exec_command",
                                "arguments": json.dumps({"cmd": "frago app ask --question codex"}),
                            },
                        }
                    ),
                    json.dumps(
                        {
                            "type": "response_item",
                            "payload": {"type": "function_call_output", "call_id": "fc_ask", "output": ask_json},
                        }
                    ),
                    json.dumps({"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "t-1", "last_agent_message": ""}}),
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        turn = codex_latest_turn_from_path(rollout)
        assert turn is not None
        assert len(turn.tool_decision_cards) == 1
        assert turn.tool_decision_cards[0]["question"] == "Codex 工具卡"

        verdict = CodexSessionAdapter().probe_turn_completion("codex-sid-1", path=rollout)
        assert verdict.done is True
        assert len(verdict.tool_decision_cards) == 1
        assert verdict.tool_decision_cards[0]["question"] == "Codex 工具卡"

    def test_opencode_three_sqlite_schemas_extract_tool_decision_cards(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Schema 1: 1.18 session + message + part
        db1 = tmp_path / "oc_118.db"
        c1 = sqlite3.connect(db1)
        c1.executescript(
            """
            CREATE TABLE session (id TEXT PRIMARY KEY, directory TEXT, title TEXT, time_created INTEGER, time_updated INTEGER);
            CREATE TABLE message (id TEXT PRIMARY KEY, session_id TEXT, time_created INTEGER, data TEXT);
            CREATE TABLE part (id TEXT PRIMARY KEY, message_id TEXT, session_id TEXT, time_created INTEGER, data TEXT);
            """
        )
        c1.execute("INSERT INTO session VALUES ('s1', '/tmp', 't', 1000, 2500)")
        c1.execute(
            "INSERT INTO message VALUES (?, ?, ?, ?)",
            ("m_u1", "s1", 1000, json.dumps({"role": "user"})),
        )
        c1.execute(
            "INSERT INTO message VALUES (?, ?, ?, ?)",
            ("m_a1", "s1", 2000, json.dumps({"role": "assistant", "parentID": "m_u1", "finish": "stop", "time": {"completed": 2500}})),
        )
        c1.execute(
            "INSERT INTO part VALUES (?, ?, ?, ?, ?)",
            (
                "p_tool",
                "m_a1",
                "s1",
                2100,
                json.dumps(
                    {
                        "type": "tool",
                        "tool": "bash",
                        "state": {
                            "status": "completed",
                            "input": {"command": "frago app ask single-choice -q oc118"},
                            "output": _make_ask_json("OpenCode 1.18 工具卡"),
                        },
                    },
                    ensure_ascii=False,
                ),
            ),
        )
        c1.commit()
        c1.close()
        monkeypatch.setenv("FRAGO_OPENCODE_DB", str(db1))
        t1 = opencode_latest_turn("s1")
        assert t1 is not None
        assert len(t1.tool_decision_cards) == 1
        assert t1.tool_decision_cards[0]["question"] == "OpenCode 1.18 工具卡"

        # Schema 2: 2.0-2.5 session_v2 + session_message inline data.content (使用真实 v2 name + state.content 数组)
        db2 = tmp_path / "oc_20.db"
        c2 = sqlite3.connect(db2)
        c2.executescript(
            """
            CREATE TABLE session_v2 (id TEXT PRIMARY KEY, directory TEXT, title TEXT, time_created INTEGER, time_updated INTEGER);
            CREATE TABLE session_message (id TEXT PRIMARY KEY, session_id TEXT, type TEXT, seq INTEGER, time_created INTEGER, time_updated INTEGER, data TEXT);
            """
        )
        c2.execute("INSERT INTO session_v2 VALUES ('s2', '/tmp', 't', 1000, 2600)")
        c2.execute(
            "INSERT INTO session_message VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("m_u2", "s2", "user", 1, 1000, 1000, json.dumps({"text": "请确认"})),
        )
        c2.execute(
            "INSERT INTO session_message VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                "m_a2",
                "s2",
                "assistant",
                2,
                2000,
                2600,
                json.dumps(
                    {
                        "finish": "stop",
                        "time": {"completed": 2600},
                        "content": [
                            {
                                "type": "tool",
                                "name": "bash",
                                "state": {
                                    "status": "completed",
                                    "input": {"command": "frago app ask single-choice -q oc20"},
                                    "content": [{"type": "text", "text": _make_ask_json("OpenCode 2.0 内联卡")}],
                                },
                            }
                        ],
                    },
                    ensure_ascii=False,
                ),
            ),
        )
        c2.commit()
        c2.close()
        monkeypatch.setenv("FRAGO_OPENCODE_DB", str(db2))
        t2 = opencode_latest_turn("s2")
        assert t2 is not None
        assert len(t2.tool_decision_cards) == 1
        assert t2.tool_decision_cards[0]["question"] == "OpenCode 2.0 内联卡"

        # Schema 3: 2.6+ session_v2 + session_message + session_part
        db3 = tmp_path / "oc_26.db"
        c3 = sqlite3.connect(db3)
        c3.executescript(
            """
            CREATE TABLE session_v2 (id TEXT PRIMARY KEY, directory TEXT, title TEXT, time_created INTEGER, time_updated INTEGER);
            CREATE TABLE session_message (id TEXT PRIMARY KEY, session_id TEXT, type TEXT, seq INTEGER, time_created INTEGER, time_updated INTEGER, data TEXT);
            CREATE TABLE session_part (id TEXT PRIMARY KEY, message_id TEXT, session_id TEXT, ordinal INTEGER, time_created INTEGER, time_updated INTEGER, data TEXT);
            """
        )
        c3.execute("INSERT INTO session_v2 VALUES ('s3', '/tmp', 't', 1000, 2700)")
        c3.execute(
            "INSERT INTO session_message VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("m_u3", "s3", "user", 1, 1000, 1000, json.dumps({"text": "请确认"})),
        )
        c3.execute(
            "INSERT INTO session_message VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("m_a3", "s3", "assistant", 2, 2000, 2700, json.dumps({"finish": "stop", "time": {"completed": 2700}, "content": []})),
        )
        c3.execute(
            "INSERT INTO session_part VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                "sp_1",
                "m_a3",
                "s3",
                0,
                2200,
                2200,
                json.dumps(
                    {
                        "type": "tool",
                        "name": "bash",
                        "state": {
                            "status": "completed",
                            "input": {"command": "frago app ask single-choice -q oc26"},
                            "content": [{"type": "text", "text": _make_ask_json("OpenCode 2.6 分表卡")}],
                        },
                    },
                    ensure_ascii=False,
                ),
            ),
        )
        c3.commit()
        c3.close()
        monkeypatch.setenv("FRAGO_OPENCODE_DB", str(db3))
        t3 = opencode_latest_turn("s3")
        assert t3 is not None
        assert len(t3.tool_decision_cards) == 1
        assert t3.tool_decision_cards[0]["question"] == "OpenCode 2.6 分表卡"

        # OpencodeSessionAdapter & watcher._verdict_to_turn_completion passthrough
        from frago.server.services.primary.watcher import _verdict_to_turn_completion

        v = TurnCompletionVerdict(
            done=True,
            turn_id="m_a3",
            final_text="",
            tool_decision_cards=t3.tool_decision_cards,
        )
        tc = _verdict_to_turn_completion("opencode", "s3", v)
        assert len(tc.tool_decision_cards) == 1
        assert tc.tool_decision_cards[0]["question"] == "OpenCode 2.6 分表卡"


# ============================================================================
# 2. 缺口二：WebUI 会话页联动冻结飞书旧卡 + decisions.py conv_key 反查
# ============================================================================


class TestGap2WebUICrossSurfaceFeishuFreeze:
    """验证 WebUI 点卡、自由编辑失配、普通续聊与纯 WebUI 零开销行为。"""

    def test_sync_external_cards_for_answer_unmatched_and_chat_and_noop(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        svc = DecisionInboxService(DecisionInboxStore(root_dir=tmp_path))
        monkeypatch.setattr(coord, "resolve_conv_key_for_session", lambda sid: "feishu:oc_e2e_1" if sid == "sess_e2e_1" else None)

        patched: list[dict[str, Any]] = []

        async def _fake_patch(
            item: dict[str, Any],
            *,
            status: str,
            summary_text: str = "",
            card_json: dict[str, Any] | None = None,
            source_surface: str | None = None,
        ) -> dict[str, Any]:
            patched.append(
                {
                    "proposal_id": item["proposal_id"],
                    "status": status,
                    "source_surface": source_surface,
                    "card_json": card_json,
                }
            )
            return {"patched": True}

        monkeypatch.setattr(coord, "patch_card_for_item", _fake_patch)

        async def _run() -> None:
            now_ts = time.time()
            # 1) 纯 WebUI 无挂起卡会话：O(1) 无操作
            res0 = await coord.sync_external_cards_after_session_reply(
                "sess_pure_webui", text="你好", is_decision_answer=False, svc=svc
            )
            assert res0 == {"resolved": 0, "superseded": 0}
            assert patched == []

            # 2) WebUI 点卡发送【answer】A · 按推荐继续 —— ... -> 最新飞书卡 resolved(green)，
            #    受 v1.5.174 渠道持久化策略保护的更早飞书并行卡保持 pending，webui 线性旧卡 superseded(grey)
            old_card = _seed_feishu_card(svc, external_message_id="om_older", now=now_ts - 20.0, turn_marker="m_old")
            old_webui = svc.register_channel_card(
                card={
                    "action_type": "single-choice",
                    "question": "线性工作台旧卡",
                    "options": [{"key": "A", "label": "继续"}],
                },
                conv_key="feishu:oc_e2e_1",
                channel="webui",
                turn_marker="m_old_webui",
                session_id="sess_e2e_1",
                now=now_ts - 15.0,
            )
            svc.bind_delivery_result(
                old_webui["proposal_id"],
                external_message_id="om_old_webui",
                channel="webui",
                conv_key="feishu:oc_e2e_1",
            )
            new_card = _seed_feishu_card(svc, external_message_id="om_newer", now=now_ts - 10.0, turn_marker="m_new")
            res1 = await coord.sync_external_cards_after_session_reply(
                "sess_e2e_1",
                text="【answer】A · 按推荐继续 —— 仅修改隔离分支，可随时回滚",
                is_decision_answer=True,
                svc=svc,
            )
            await asyncio.sleep(0.02)
            assert res1 == {"resolved": 1, "superseded": 1}
            assert svc.get(new_card["proposal_id"])["status"] == "resolved"
            assert svc.get(old_card["proposal_id"])["status"] == "pending"
            assert svc.get(old_webui["proposal_id"])["status"] == "superseded"
            assert any(
                p["proposal_id"] == new_card["proposal_id"]
                and p["status"] == "answered"
                and p["source_surface"] == "webui"
                for p in patched
            )
            assert any(
                p["proposal_id"] == old_webui["proposal_id"]
                and p["status"] == "superseded"
                for p in patched
            )

            # 3) 自由编辑后无法匹配选项的【answer】 -> 飞书持久化卡受 v1.5.174 保护保持 pending，webui 线性卡降级 superseded
            patched.clear()
            c3 = _seed_feishu_card(svc, external_message_id="om_free_edit", now=now_ts - 5.0, turn_marker="m_free")
            c3_webui = svc.register_channel_card(
                card={"action_type": "single-choice", "question": "自由编辑旧卡", "options": [{"key": "A", "label": "好"}]},
                conv_key="feishu:oc_e2e_1",
                channel="webui",
                turn_marker="m_free_webui",
                session_id="sess_e2e_1",
                now=now_ts - 4.0,
            )
            svc.bind_delivery_result(
                c3_webui["proposal_id"],
                external_message_id="om_free_webui",
                channel="webui",
                conv_key="feishu:oc_e2e_1",
            )
            res2 = await coord.sync_external_cards_after_session_reply(
                "sess_e2e_1",
                text="【answer】我手写了一段不在选项里的话",
                is_decision_answer=True,
                svc=svc,
            )
            await asyncio.sleep(0.02)
            assert res2 == {"resolved": 0, "superseded": 1}
            assert svc.get(c3["proposal_id"])["status"] == "pending"
            assert svc.get(c3_webui["proposal_id"])["status"] == "superseded"
            assert patched[0]["proposal_id"] == c3_webui["proposal_id"]
            assert patched[0]["status"] == "superseded"
            assert patched[0]["source_surface"] == "webui"

            # 4) 普通续聊消息 -> 飞书持久化卡受 v1.5.174 保护保持 pending，webui 线性卡 superseded
            patched.clear()
            c4 = _seed_feishu_card(svc, external_message_id="om_chat", now=now_ts - 2.0, turn_marker="m_chat")
            c4_webui = svc.register_channel_card(
                card={"action_type": "single-choice", "question": "续聊旧卡", "options": [{"key": "A", "label": "好"}]},
                conv_key="feishu:oc_e2e_1",
                channel="webui",
                turn_marker="m_chat_webui",
                session_id="sess_e2e_1",
                now=now_ts - 1.0,
            )
            svc.bind_delivery_result(
                c4_webui["proposal_id"],
                external_message_id="om_chat_webui",
                channel="webui",
                conv_key="feishu:oc_e2e_1",
            )
            res3 = await coord.sync_external_cards_after_session_reply(
                "sess_e2e_1",
                text="先别管刚才那张卡，帮我看下日志",
                is_decision_answer=False,
                svc=svc,
            )
            await asyncio.sleep(0.02)
            assert res3 == {"resolved": 0, "superseded": 1}
            assert svc.get(c4["proposal_id"])["status"] == "pending"
            assert svc.get(c4_webui["proposal_id"])["status"] == "superseded"

        asyncio.run(_run())

    def test_parse_human_answer_text_variants(self) -> None:
        opts = [
            {"key": "A", "label": "甲", "effect": "效果A"},
            {"key": "B", "label": "乙", "effect": "效果B"},
        ]
        p1 = parse_human_answer_text("【answer】A · 甲 —— 效果A\n\n请尽快处理", options=opts, action_type="single-choice")
        assert p1 == {"choice": "A", "choices": ["A"], "answer_text": None, "note": "请尽快处理"}
        p2 = parse_human_answer_text("【answer】A · 甲、B · 乙", options=opts, action_type="multi-choice")
        assert p2 is not None and p2["choices"] == ["A", "B"]
        # 单选卡给多个 key -> 拒绝解析
        assert parse_human_answer_text("【answer】A、B", options=opts, action_type="single-choice") is None
        # 非法 key -> 拒绝解析
        assert parse_human_answer_text("【answer】Z · 不存在", options=opts, action_type="single-choice") is None
        # 驳回格式：跨 single-choice / text-answer / choice-and-text 全部识别为 approved=False，绝不反转为批准
        for atype in ("single-choice", "text-answer", "choice-and-text"):
            pr1 = parse_human_answer_text("【answer】驳回：请给一句标语\n\n暂缓发布", options=opts, action_type=atype)
            assert pr1 == {
                "approved": False,
                "choice": None,
                "choices": [],
                "answer_text": None,
                "note": "暂缓发布",
            }
            pr2 = parse_human_answer_text("【answer】已驳回", options=opts, action_type=atype)
            assert pr2 is not None and pr2.get("approved") is False and pr2.get("note") == "已驳回"

    def test_sync_external_cards_reject_does_not_invert_to_resolved(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Probe B 回归：WebUI 驳回【answer】驳回：… 对 text-answer / choice-and-text / single-choice 一律落盘 rejected 灰卡。"""
        from frago.server.services import channel_card_coordinator as coord

        svc = DecisionInboxService(DecisionInboxStore(root_dir=tmp_path))
        monkeypatch.setattr(coord, "resolve_conv_key_for_session", lambda sid: "feishu:cli_a:oc_g1")

        patched: list[dict[str, Any]] = []

        async def _fake_patch(item: dict[str, Any], *, status: str, source_surface: str = "", **_kw: Any) -> dict[str, Any]:
            patched.append({"proposal_id": item["proposal_id"], "status": status, "source_surface": source_surface})
            return {"patched": True}

        monkeypatch.setattr(coord, "patch_card_for_item", _fake_patch)

        async def _run() -> None:
            now_ts = time.time()
            for idx, (atype, opts) in enumerate(
                [
                    ("text-answer", []),
                    ("choice-and-text", [{"key": "A", "label": "甲", "effect": "效果A"}]),
                    ("single-choice", [{"key": "A", "label": "甲", "effect": "效果A"}]),
                ]
            ):
                patched.clear()
                card = _seed_feishu_card(
                    svc,
                    action_type=atype,
                    options=opts,
                    external_message_id=f"om_rej_{idx}",
                    now=now_ts + idx,
                    turn_marker=f"m_rej_{idx}",
                )
                res = await coord.sync_external_cards_after_session_reply(
                    "sess_e2e_1",
                    text="【answer】驳回：请确认本次变更\n\n暂缓发版",
                    is_decision_answer=True,
                    svc=svc,
                )
                await asyncio.sleep(0.02)
                assert res == {"resolved": 0, "rejected": 1, "superseded": 0}
                stored = svc.get(card["proposal_id"])
                assert stored["status"] == "rejected"
                assert stored["resolution"]["note"] == "暂缓发版"
                assert len(patched) == 1
                assert patched[0]["status"] == "rejected"
                assert patched[0]["source_surface"] == "webui"

        asyncio.run(_run())


# ============================================================================
# 3. 缺口三：飞书决策卡满宽布局、方案 3A 防截断与双构建器等价性
# ============================================================================


class TestGap3FullWidthAndScheme3AAntiTruncation:
    """校验本体、后端构建器与随包飞书配方常量完全对齐及视觉防截断护栏。"""

    def test_bidirectional_constant_equivalence_with_ontology_and_recipe(self) -> None:
        caps = load_feishu_decision_card_limits()
        feishu_send = _load_recipe_module(
            "src/frago/resources/recipes/atomic/system/feishu_send_message/recipe.py",
            "test_feishu_send_message_e2e2",
        )
        assert caps["decision_card_width_mode"] == "fill"
        assert caps["decision_button_width"] == "fill"
        assert caps["decision_button_max_display_units"] == 32
        assert caps["decision_card_width_mode"] == feishu_send.DECISION_CARD_WIDTH_MODE
        assert caps["decision_button_width"] == feishu_send.DECISION_BUTTON_WIDTH
        assert caps["decision_button_max_display_units"] == feishu_send.DECISION_BUTTON_MAX_DISPLAY_UNITS

    def test_all_four_card_types_full_width_prefixes_dedup_and_32_unit_cap(self) -> None:
        feishu_send = _load_recipe_module(
            "src/frago/resources/recipes/atomic/system/feishu_send_message/recipe.py",
            "test_feishu_send_message_e2e2_types",
        )
        long_label = "打磨飞书原生卡片与云文档同步全链路不截断测试方案"
        options = [
            {"key": "A", "label": long_label, "effect": "完整效果说明", "recommended": True, "reversible": True},
            {"key": "B", "label": "B", "effect": "KEY 与 label 相同不重复", "reversible": True},
            {"key": "C", "label": "永久删除全部历史快照与索引数据", "effect": "不可撤回删除", "reversible": False},
        ]

        # 1) single-choice
        sc_payload = {
            "type": "single-choice",
            "correlation_id": "dec_sc_1",
            "question": "请选择发布路线",
            "options": options,
        }
        c_backend = build_decision_card_2_0(sc_payload, now=1700000000.0)
        c_recipe = feishu_send.build_decision_card_2_0(sc_payload, now=1700000000.0)
        assert c_backend == c_recipe

        assert c_backend["config"]["wide_screen_mode"] is True
        assert c_backend["config"]["width_mode"] == "fill"
        btns = [e for e in c_backend["body"]["elements"] if e.get("tag") == "button"]
        assert len(btns) == 3
        for b in btns:
            assert b["width"] == "fill"
            txt = b["text"]["content"]
            assert display_units(txt) <= 32, f"Button exceeded 32 units: {txt!r}"
        # 三档前缀 + KEY == label 去重
        assert btns[0]["text"]["content"].startswith("★ A · ")
        assert btns[1]["text"]["content"] == "B"  # 绝不出现 "B · B"
        assert btns[2]["text"]["content"].startswith("⚠ C · ")
        assert "[推荐]" not in json.dumps(c_backend, ensure_ascii=False)
        # 正文完整保留未截断短名与效果
        md_body = c_backend["body"]["elements"][0]["content"]
        assert long_label in md_body
        assert "- **B**" in md_body and "B · B" not in md_body

        # 2) text-answer: 按钮视觉收敛至 <=32，但 value.suggestion_text 保留完整原文
        long_sug = "请先在独立隔离分支完成全部单元测试并交测试专员验收后再向我汇报"
        ta_payload = {
            "type": "text-answer",
            "correlation_id": "dec_ta_1",
            "question": "请输入下一步指令",
            "suggestions": [long_sug],
        }
        ta_card = build_decision_card_2_0(ta_payload)
        assert ta_card == feishu_send.build_decision_card_2_0(ta_payload)
        assert ta_card["config"]["wide_screen_mode"] is True
        assert ta_card["config"]["width_mode"] == "fill"
        sug_btn = [e for e in ta_card["body"]["elements"] if e.get("tag") == "button"][0]
        assert sug_btn["width"] == "fill"
        assert display_units(sug_btn["text"]["content"]) <= 32
        assert sug_btn["value"]["suggestion_text"] == long_sug
        form_el = [e for e in ta_card["body"]["elements"] if e.get("tag") == "form"][0]
        submit_btn = [e for e in form_el["elements"] if e.get("tag") == "button"][0]
        assert submit_btn["width"] == "fill"

        # 3) multi-choice & choice-and-text: 满宽 + 下拉项去 [推荐] 方括号改 ★/⚠
        for ctype in ("multi-choice", "choice-and-text"):
            p = {
                "type": ctype,
                "correlation_id": f"dec_{ctype}",
                "question": "多选/混合测试",
                "options": options,
            }
            built = build_decision_card_2_0(p)
            assert built == feishu_send.build_decision_card_2_0(p)
            assert built["config"]["wide_screen_mode"] is True
            assert built["config"]["width_mode"] == "fill"
            assert "[推荐]" not in json.dumps(built, ensure_ascii=False)
            form = [e for e in built["body"]["elements"] if e.get("tag") == "form"][0]
            select = form["elements"][0]
            assert select["options"][0]["text"]["content"].startswith("★ A · ")
            assert select["options"][1]["text"]["content"] == "B"
            assert select["options"][2]["text"]["content"].startswith("⚠ C · ")
            fbtn = [e for e in form["elements"] if e.get("tag") == "button"][0]
            assert fbtn["width"] == "fill"

        # 取消按钮文案视觉宽度自证 <= 32
        assert display_units("取消自动选（留待我手动决定）") == 28 <= 32

    def test_frozen_cards_header_sunk_question_and_sanitized_copy(self) -> None:
        for st, expected_header, expected_tpl in (
            ("answered", "已提交决策", "green"),
            ("auto_selected", "已按倒计时自动选择", "turquoise"),
            ("superseded", "本卡已失效", "grey"),
            ("rejected", "已驳回决策", "grey"),
            ("expired", "本卡已过期", "grey"),
        ):
            card = build_frozen_card_2_0(
                status=st,
                original_question="是否切换为飞书原生卡片方案？",
                summary_text="【answer】已在 WebUI 由 ou_abcd12345678 确认",
                source_surface="webui",
                selected_display="A · 打磨飞书原生卡片" if st in ("answered", "auto_selected") else "",
                decided_at=1700000180.0,
            )
            assert card["config"]["wide_screen_mode"] is True
            assert card["config"]["width_mode"] == "fill"
            assert card["header"]["title"]["content"] == expected_header
            assert card["header"]["template"] == expected_tpl
            body_md = card["body"]["elements"][0]["content"]
            assert body_md.startswith("**原问题**：是否切换为飞书原生卡片方案？")
            dumped = json.dumps(card, ensure_ascii=False)
            assert "WebUI" not in dumped
            assert "【answer】" not in dumped
            assert "ou_abcd12345678" not in dumped
            # 冻结卡严禁残留任何可点击交互组件
            assert '"tag": "button"' not in dumped
            assert '"tag": "form"' not in dumped


# ============================================================================
# 4. 缺口四 & 双冻结卡构建器收口：PM 04 第 V.4 节 5 条硬断言 + 全生命周期验证
# ============================================================================


class TestGap4CountdownAutoSelectAndDualBuilderConsolidation:
    """严格验证 PM 04 五条硬断言、阶梯刷新、60s 离线宽限窗、CAS 竞态与双构建器字节一致性。"""

    def test_pm_assertion_1_auto_select_produces_no_human_decision_receipt_and_discloses_non_human_wakeup(
        self, tmp_path: Path
    ) -> None:
        """硬断言 ①：倒计时自动选不产生 HumanDecisionReceipt 且唤醒词明示非人类确认。"""
        svc = DecisionInboxService(DecisionInboxStore(root_dir=tmp_path))
        t0 = 1700000000.0
        item = _seed_feishu_card(svc, auto_select_after=180, now=t0)
        assert item["auto_select_state"] == "armed"
        assert item["auto_select_option"] == "A"
        assert item["auto_select_seconds"] == 180
        assert item["auto_select_at"] == pytest.approx(t0 + 180.0)

        patched_cards: list[tuple[str, dict[str, Any] | None]] = []
        wakeups: list[str] = []

        async def _fake_patch(it: dict[str, Any], *, status: str, card_json: dict[str, Any] | None = None, **_kw: Any) -> dict[str, Any]:
            patched_cards.append((status, card_json))
            return {"patched": True}

        async def _fake_wake(_it: dict[str, Any], *, canonical_answer: str, **_kw: Any) -> bool:
            wakeups.append(canonical_answer)
            return True

        stats = asyncio.run(
            coord.run_auto_select_tick(svc=svc, now=t0 + 185.0, patcher=_fake_patch, waker=_fake_wake)
        )
        assert stats["triggered"] == 1
        saved = svc.get(item["proposal_id"], now=t0 + 185.0)
        assert saved["status"] == "resolved"
        assert saved["auto_select_state"] == "triggered"
        res = saved["resolution"]
        assert res["mode"] == "auto_select_countdown"
        assert res["principal_kind"] == "system_auto_select"
        assert "receipt_id" not in res
        # 本体投影校验：绝不产生 HumanDecisionReceipt
        proj = project_decision_inbox_item_dict(saved)
        assert proj.receipt is None
        assert proj.auto_select_state is not None and proj.auto_select_state.value == "triggered"

        # 冻结卡为 turquoise 「已按倒计时自动选择」
        assert len(patched_cards) == 1
        p_status, p_card = patched_cards[0]
        assert p_status == "auto_selected"
        assert p_card is not None
        assert p_card["header"]["template"] == "turquoise"
        assert p_card["header"]["title"]["content"] == "已按倒计时自动选择"

        # 唤醒词带【answer】前缀且显式申明非人类确认
        assert len(wakeups) == 1
        assert wakeups[0].startswith("【answer】A · ")
        assert "非人类亲手确认" in wakeups[0]
        assert "不可逆操作仍须重新请示" in wakeups[0]

    def test_pm_assertion_2_irreversible_option_with_auto_select_rejected_by_cli_and_service(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """硬断言 ②：不可逆选项配 --auto-select-after 同时被 CLI 与 DecisionInboxService 双层拒绝。"""
        from tests.conftest import clean_frago_env

        clean_frago_env(monkeypatch)
        runner = CliRunner()
        # CLI 层拒绝：任一选项标记 irreversible（哪怕不是推荐项）
        res_cli = runner.invoke(
            ask_group,
            [
                "single-choice",
                "-q", "是否清理目录？",
                "-o", "A|保留现状|安全无副作用|recommended",
                "-o", "B|永久删除|彻底清除|irreversible",
                "--auto-select-after", "180",
            ],
        )
        assert res_cli.exit_code != 0
        assert "不可撤回" in res_cli.output or "irreversible" in res_cli.output.lower()
        assert "[Fix]" in res_cli.output

        # CLI 层其它违规组合：--from-teammate / 非 single-choice / 无 --recommended / 越界秒数 / 互斥 --no-auto-select
        for bad_args in (
            [
                "single-choice", "-q", "队友请求", "--from-teammate",
                "--request", "请放行", "--changes", "修改配置",
                "-o", "A|同意|放行|recommended", "--auto-select-after", "180",
            ],
            [
                "multi-choice", "-q", "多选",
                "-o", "A|甲|1|recommended", "-o", "B|乙|2", "--auto-select-after", "180",
            ],
            [
                "single-choice", "-q", "无推荐", "-o", "A|甲|1", "-o", "B|乙|2", "--auto-select-after", "180",
            ],
            [
                "single-choice", "-q", "过短", "-o", "A|甲|1|recommended", "--auto-select-after", "10",
            ],
            [
                "single-choice", "-q", "过长", "-o", "A|甲|1|recommended", "--auto-select-after", "9999",
            ],
            [
                "single-choice", "-q", "互斥", "-o", "A|甲|1|recommended",
                "--auto-select-after", "180", "--no-auto-select",
            ],
        ):
            r = runner.invoke(ask_group, bad_args)
            assert r.exit_code != 0, f"CLI should reject {bad_args}"

        # CLI 合法单选可逆推荐卡通过并输出 auto_select_after
        res_ok = runner.invoke(
            ask_group,
            [
                "single-choice",
                "-q", "选择测试分支",
                "-o", "A|隔离分支|可随时删除|recommended",
                "-o", "B|保持现状|不动",
                "--auto-select-after", "180",
            ],
        )
        assert res_ok.exit_code == 0, res_ok.output
        parsed_out = json.loads(res_ok.output)
        assert parsed_out["data"]["auto_select_after"] == 180

        # Service 层双层硬拒：即使绕过 CLI 直接调 DecisionInboxService 同样抛异常
        svc = DecisionInboxService(DecisionInboxStore(root_dir=tmp_path))
        with pytest.raises(InvalidDecisionTransitionError, match="不可撤回"):
            svc.propose(
                question="含不可逆选项的卡片",
                action_type="single-choice",
                options=[
                    {"key": "A", "label": "安全项", "effect": "可逆", "recommended": True, "reversible": True},
                    {"key": "B", "label": "危险项", "effect": "不可逆", "reversible": False},
                ],
                recommended="A",
                channel="feishu",
                conv_key="feishu:oc_irrev",
                auto_select_after=180,
                deliver_to_channel=False,
            )

    def test_pm_assertion_3_snooze_cancels_countdown_and_unsnooze_or_undo_never_resurrects(
        self, tmp_path: Path
    ) -> None:
        """硬断言 ③：snooze -> unsnooze 与 snooze -> undo 均保持 cancelled，永不复活为 armed。"""
        svc = DecisionInboxService(DecisionInboxStore(root_dir=tmp_path))
        t0 = 1700000000.0

        # 路径 A: snooze -> unsnooze
        item1 = _seed_feishu_card(svc, auto_select_after=180, now=t0, turn_marker="m_sn1")
        assert item1["auto_select_state"] == "armed"
        snoozed1 = svc.snooze(item1["proposal_id"], actor="human", now=t0 + 10)
        assert snoozed1["status"] == "snoozed"
        assert snoozed1["auto_select_state"] == "cancelled"
        unsnoozed1 = svc.unsnooze(item1["proposal_id"], actor="human", now=t0 + 20)
        assert unsnoozed1["status"] == "pending"
        assert unsnoozed1["auto_select_state"] == "cancelled"
        assert svc.list_armed_auto_select() == []

        # 路径 B: snooze -> undo
        item2 = _seed_feishu_card(svc, auto_select_after=180, now=t0, turn_marker="m_sn2")
        assert item2["auto_select_state"] == "armed"
        snoozed2 = svc.snooze(item2["proposal_id"], actor="human", now=t0 + 10)
        assert snoozed2["auto_select_state"] == "cancelled"
        undone2 = svc.undo(item2["proposal_id"], actor="human", now=t0 + 20)
        assert undone2["status"] == "pending"
        assert undone2["auto_select_state"] == "cancelled"
        # 即使到达原到期时间也绝不触发
        outcome, _ = svc.trigger_auto_select_if_due(item2["proposal_id"], now=t0 + 185)
        assert outcome == "inactive"

    def test_pm_assertion_4_pure_webui_session_never_silently_arms_countdown(
        self, tmp_path: Path
    ) -> None:
        """硬断言 ④：纯 WebUI 会话（无可见倒计时渲染表面）绝不静默布防倒计时。"""
        svc = DecisionInboxService(DecisionInboxStore(root_dir=tmp_path))
        for channel in (None, "webui", "cli", "workbench"):
            item = svc.propose(
                question=f"纯桌面/WebUI 决策 ({channel})",
                action_type="single-choice",
                options=[
                    {"key": "A", "label": "继续", "effect": "可逆", "recommended": True, "reversible": True},
                    {"key": "B", "label": "取消", "effect": "可逆", "reversible": True},
                ],
                recommended="A",
                channel=channel,
                session_id="sess_webui_only",
                auto_select_after=180,
                deliver_to_channel=False,
                now=1700000000.0,
            )
            assert item["auto_select_state"] == "none"
            assert item["auto_select_at"] is None
        assert svc.list_armed_auto_select() == []

    def test_pm_assertion_5_cancel_auto_select_never_misfreezes_and_dual_builders_byte_identical(
        self, tmp_path: Path
    ) -> None:
        """硬断言 ⑤：飞书点取消自动选返回 pending + 活跃 card_override 绝不误冻；四类冻结卡双路径字节一致。"""
        feishu_stream = _load_recipe_module(
            "src/frago/resources/recipes/atomic/system/feishu_stream_messages/recipe.py",
            "test_feishu_stream_e2e2",
        )
        svc = DecisionInboxService(DecisionInboxStore(root_dir=tmp_path))
        t0 = 1700000000.0
        item = _seed_feishu_card(svc, auto_select_after=180, now=t0)

        # 验证飞书初始待决卡包含 <local_datetime> 与「取消自动选（留待我手动决定）」按钮
        initial_card = build_decision_card_2_0(build_outbound_decision_card(item), now=t0)
        initial_dump = json.dumps(initial_card, ensure_ascii=False)
        assert "<local_datetime" in initial_dump
        assert "取消自动选（留待我手动决定）" in initial_dump
        assert '"action": "cancel_auto_select"' in initial_dump

        # 模拟飞书事件 -> build_card_action_event -> handle_card_action
        fake_event = SimpleNamespace(
            event=SimpleNamespace(
                operator=SimpleNamespace(open_id="ou_owner_e2e", user_id="u_1"),
                action=SimpleNamespace(
                    value={"correlation_id": item["proposal_id"], "action": "cancel_auto_select"},
                    form_value={},
                ),
                context=SimpleNamespace(open_message_id="om_e2e_1", open_chat_id="oc_e2e_1", chat_type="p2p"),
            )
        )
        action_evt = feishu_stream.build_card_action_event(fake_event, secret_profile="bot1")
        assert action_evt["submission"]["action_kind"] == "cancel_auto_select"
        assert action_evt["submission"]["raw_value"]["action"] == "cancel_auto_select"

        code, body = asyncio.run(coord.handle_card_action(action_evt, svc=svc, now=t0 + 25.0))
        assert code == 200
        assert body["ok"] is True
        assert body["status"] == "pending"
        assert body["auto_select_state"] == "cancelled"
        assert body["dispatched"] is False
        assert isinstance(body["card_override"], dict)

        # 透传给 feishu_stream_messages._handle_card_action，确认返回活跃待决卡而非冻结卡
        from unittest.mock import patch

        rec = feishu_stream.FeishuStreamMessages({"secret_profile": "bot1"})
        with patch.object(
            feishu_stream.FeishuStreamMessages,
            "bus",
            new=SimpleNamespace(_call=lambda _path, _payload, timeout=2.3: body),
        ):
            resp = rec._handle_card_action(fake_event)
        returned_card = resp["card"]["data"] if isinstance(resp, dict) else resp.card.data
        assert returned_card == body["card_override"]
        returned_dump = json.dumps(returned_card, ensure_ascii=False)
        # 必须仍包含可点选项按钮（未被误冻！），且倒计时条与取消按钮已移除
        assert '"action": "select_option"' in returned_dump
        assert "<local_datetime" not in returned_dump
        assert "cancel_auto_select" not in returned_dump

        # 若服务器旧版未返 card_override 且 status=="pending"，stream 配方也绝不误冻
        body_no_override = {k: v for k, v in body.items() if k != "card_override"}
        rec2 = feishu_stream.FeishuStreamMessages({})
        with patch.object(
            feishu_stream.FeishuStreamMessages,
            "bus",
            new=SimpleNamespace(_call=lambda _path, _payload, timeout=2.3: body_no_override),
        ):
            resp2 = rec2._handle_card_action(fake_event)
        card2 = resp2.get("card") if isinstance(resp2, dict) else getattr(resp2, "card", None)
        assert card2 is None

        # 验证四类终态冻结卡在 patch_card 路径与回调 card_override 路径字节级完全一致
        # 1) answered
        it_ans = _seed_feishu_card(svc, now=t0, turn_marker="m_eq_ans")
        _, ans_body = asyncio.run(
            coord.handle_card_action(
                {
                    "correlation_id": it_ans["proposal_id"],
                    "operator": {"open_id": "ou_owner_e2e"},
                    "submission": {"selected_keys": ["A"]},
                },
                svc=svc,
                now=t0 + 5,
            )
        )
        ans_saved = svc.get(it_ans["proposal_id"], now=t0 + 5)
        assert ans_body["card_override"] == build_frozen_card_from_item(ans_saved, status="answered", source_surface="feishu")

        # 2) auto_selected (callback 409 vs patch_card)
        it_auto = _seed_feishu_card(svc, auto_select_after=60, now=t0, turn_marker="m_eq_auto")
        outcome, auto_saved = svc.trigger_auto_select_if_due(it_auto["proposal_id"], now=t0 + 62)
        assert outcome == "triggered" and auto_saved is not None
        code_auto, body_auto = asyncio.run(
            coord.handle_card_action(
                {
                    "correlation_id": it_auto["proposal_id"],
                    "operator": {"open_id": "ou_owner_e2e"},
                    "submission": {"selected_keys": ["B"]},
                },
                svc=svc,
                now=t0 + 65,
            )
        )
        assert code_auto == 409
        assert body_auto["status"] == "auto_selected"
        assert body_auto["card_override"] == build_frozen_card_from_item(auto_saved, status="auto_selected")

        # 3) superseded
        it_sup = _seed_feishu_card(svc, now=t0, turn_marker="m_eq_sup")
        sup_saved = svc.supersede(it_sup["proposal_id"], reason="已在飞书发送新消息，本卡自动失效", now=t0 + 5)
        code_sup, body_sup = asyncio.run(
            coord.handle_card_action(
                {
                    "correlation_id": it_sup["proposal_id"],
                    "operator": {"open_id": "ou_owner_e2e"},
                    "submission": {"selected_keys": ["A"]},
                },
                svc=svc,
                now=t0 + 6,
            )
        )
        assert code_sup == 409
        assert body_sup["card_override"] == build_frozen_card_from_item(sup_saved, status="superseded")

        # 4) rejected
        it_rej = _seed_feishu_card(svc, now=t0, turn_marker="m_eq_rej")
        rej_saved = svc.reject(it_rej["proposal_id"], note="暂不执行", actor="webui", now=t0 + 5)
        code_rej, body_rej = asyncio.run(
            coord.handle_card_action(
                {
                    "correlation_id": it_rej["proposal_id"],
                    "operator": {"open_id": "ou_owner_e2e"},
                    "submission": {"selected_keys": ["A"]},
                },
                svc=svc,
                now=t0 + 6,
            )
        )
        assert code_rej == 409
        assert body_rej["status"] == "rejected"
        assert body_rej["card_override"] == build_frozen_card_from_item(rej_saved, status="rejected")

    def test_milestones_offline_grace_window_and_cas_race(self, tmp_path: Path) -> None:
        """验证阶梯刷新（60/30/10 与 >300s 追加 300/180）、60s 离线宽限窗与 CAS 并发零双发。"""
        svc = DecisionInboxService(DecisionInboxStore(root_dir=tmp_path))
        t0 = 1700000000.0

        # 1) 阶梯刷新：600s 卡片覆盖 300/180/60/30/10，且受 10s 最小间隔约束
        _seed_feishu_card(svc, auto_select_after=600, now=t0, turn_marker="m_ms")
        patched_times: list[float] = []

        async def _patch_ok(_it: dict[str, Any], **_kw: Any) -> dict[str, Any]:
            patched_times.append(1.0)
            return {"patched": True}

        # 未跨节点不刷新
        st0 = asyncio.run(coord.run_auto_select_tick(svc=svc, now=t0 + 100.0, patcher=_patch_ok))
        assert st0["patched"] == 0
        # 跨过 300s 节点（剩余 298s）触发刷新
        st1 = asyncio.run(coord.run_auto_select_tick(svc=svc, now=t0 + 302.0, patcher=_patch_ok))
        assert st1["patched"] == 1
        # 2 秒后再 tick（间隔 < 10s）不重复刷新
        st2 = asyncio.run(coord.run_auto_select_tick(svc=svc, now=t0 + 304.0, patcher=_patch_ok))
        assert st2["patched"] == 0
        # 跨过 60s 节点刷新
        st3 = asyncio.run(coord.run_auto_select_tick(svc=svc, now=t0 + 541.0, patcher=_patch_ok))
        assert st3["patched"] == 1
        assert len(patched_times) == 2

        # 2) 60s 离线宽限窗：超过 60s 退让为 cancelled + pending + 离线提示，零唤醒
        item_off = _seed_feishu_card(svc, auto_select_after=180, now=t0, turn_marker="m_off")
        off_patches: list[dict[str, Any] | None] = []
        off_wakes: list[str] = []

        async def _patch_off(_it: dict[str, Any], *, card_json: dict[str, Any] | None = None, **_kw: Any) -> dict[str, Any]:
            off_patches.append(card_json)
            return {"patched": True}

        async def _wake_off(_it: dict[str, Any], *, canonical_answer: str, **_kw: Any) -> bool:
            off_wakes.append(canonical_answer)
            return True

        st_off = asyncio.run(
            coord.run_auto_select_tick(svc=svc, now=t0 + 180.0 + 75.0, patcher=_patch_off, waker=_wake_off)
        )
        assert st_off["offline_cancelled"] == 1
        assert st_off["triggered"] == 0
        assert off_wakes == []
        saved_off = svc.get(item_off["proposal_id"], now=t0 + 255.0)
        assert saved_off["status"] == "pending"
        assert saved_off["auto_select_state"] == "cancelled"
        assert any("已暂停自动选择，请手动确认" in json.dumps(c, ensure_ascii=False) for c in off_patches if c)

        # 3) 毫秒级并发 CAS 竞争：人类点卡与倒计时触发同刻到达，仅一方胜出
        item_race = _seed_feishu_card(svc, auto_select_after=60, now=t0, turn_marker="m_race")
        barrier = threading.Barrier(2)
        results: dict[str, Any] = {}

        def _t_trigger() -> None:
            barrier.wait()
            results["auto"] = svc.trigger_auto_select_if_due(item_race["proposal_id"], now=t0 + 60.5)[0]

        def _t_human() -> None:
            barrier.wait()
            try:
                svc.resolve(item_race["proposal_id"], choice="B", actor="human", now=t0 + 60.5)
                results["human"] = "resolved"
            except Exception:
                results["human"] = "conflict"

        th1 = threading.Thread(target=_t_trigger)
        th2 = threading.Thread(target=_t_human)
        th1.start()
        th2.start()
        th1.join(timeout=5)
        th2.join(timeout=5)
        winners = int(results.get("auto") == "triggered") + int(results.get("human") == "resolved")
        assert winners == 1, f"Exactly one side must win CAS race, got {results}"

    def test_workbench_cancel_auto_select_and_snooze_api_endpoints(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """校验 POST /api/workbench/decisions/{id}/cancel-auto-select 与 snooze 同步撤除飞书倒计时条。"""
        from frago.decision_inbox import service as svc_mod
        from frago.server.routes import decisions as decisions_route

        svc = DecisionInboxService(DecisionInboxStore(root_dir=tmp_path))
        monkeypatch.setattr(svc_mod, "get_decision_inbox_service", lambda root_dir=None: svc)
        monkeypatch.setattr(decisions_route, "get_decision_inbox_service", lambda root_dir=None: svc)

        async def _empty_rows() -> list[dict[str, Any]]:
            return []

        monkeypatch.setattr(decisions_route, "collect_workbench_session_rows", _empty_rows)

        patched: list[tuple[str, dict[str, Any] | None]] = []

        async def _fake_patch(
            _it: dict[str, Any],
            *,
            status: str,
            card_json: dict[str, Any] | None = None,
            **_kw: Any,
        ) -> dict[str, Any]:
            patched.append((status, card_json))
            return {"patched": True}

        monkeypatch.setattr(coord, "patch_card_for_item", _fake_patch)

        client = TestClient(create_app(), base_url="http://127.0.0.1:8093", client=("127.0.0.1", 50000))
        it1 = _seed_feishu_card(svc, auto_select_after=180, turn_marker="m_api_cancel")
        r1 = client.post(f"/api/workbench/decisions/{it1['proposal_id']}/cancel-auto-select", json={"actor": "human"})
        assert r1.status_code == 200
        assert r1.json()["outcome"] == "cancelled"
        assert r1.json()["item"]["auto_select_state"] == "cancelled"
        assert r1.json()["item"]["status"] == "pending"
        assert len(patched) == 1
        assert patched[0][0] == "pending"
        assert "<local_datetime" not in json.dumps(patched[0][1], ensure_ascii=False)

        # snooze 也会同步取消倒计时并刷新飞书卡
        patched.clear()
        it2 = _seed_feishu_card(svc, auto_select_after=180, turn_marker="m_api_snooze")
        r2 = client.post(f"/api/workbench/decisions/{it2['proposal_id']}/snooze", json={"actor": "human"})
        assert r2.status_code == 200
        assert r2.json()["item"]["status"] == "snoozed"
        assert r2.json()["item"]["auto_select_state"] == "cancelled"
        assert len(patched) == 1
        assert patched[0][0] == "pending"

    def test_global_config_decision_auto_select_default_off_and_opt_in(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """校验全局默认关闭（零先验不静默开启）与显式开启后对合规范单选可逆卡自动布防。"""
        from frago.init import config_manager
        from frago.init.models import DecisionAutoSelectConfig

        svc = DecisionInboxService(DecisionInboxStore(root_dir=tmp_path))

        # 默认关闭：不传 --auto-select-after 绝不自动布防
        monkeypatch.setattr(
            config_manager,
            "get_decision_auto_select_settings",
            lambda: DecisionAutoSelectConfig(enabled=False, default_seconds=180),
        )
        i_off = _seed_feishu_card(svc, auto_select_after=None, turn_marker="m_cfg_off")
        assert i_off["auto_select_state"] == "none"

        # 主动开启全局开关：合规范可逆单选推荐卡自动布防；显式 --no-auto-select 或含不可逆项静默走人工
        monkeypatch.setattr(
            config_manager,
            "get_decision_auto_select_settings",
            lambda: DecisionAutoSelectConfig(enabled=True, default_seconds=240),
        )
        i_on = _seed_feishu_card(svc, auto_select_after=None, turn_marker="m_cfg_on")
        assert i_on["auto_select_state"] == "armed"
        assert i_on["auto_select_seconds"] == 240

        i_dis = _seed_feishu_card(
            svc, auto_select_after=None, auto_select_disabled=True, turn_marker="m_cfg_dis"
        )
        assert i_dis["auto_select_state"] == "none"

        i_irrev = _seed_feishu_card(
            svc,
            options=[
                {"key": "A", "label": "安全项", "effect": "可逆", "recommended": True, "reversible": True},
                {"key": "B", "label": "破坏项", "effect": "不可逆", "reversible": False},
            ],
            auto_select_after=None,
            turn_marker="m_cfg_irrev",
        )
        assert i_irrev["auto_select_state"] == "none"
