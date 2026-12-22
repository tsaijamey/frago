"""会话自有消息队列与 [end, end-5] 轮交互卡门控测试。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from frago.server.services import session_observer, workbench_queue
from frago.session import record_reader
from frago.session.unified_record import UnifiedRecord

CC_SID = "00a02979-7eb4-5c70-94ae-867c8281e3f6"

DECISION_FENCE = (
    "请确认发布方案：\n\n"
    "```answer-needed-by-human\n"
    "question: 是否立即发布？\n"
    "options:\n"
    "  - key: A\n"
    "    label: 立即发布\n"
    "    will: 推送并打标签\n"
    "  - key: B\n"
    "    label: 暂缓\n"
    "    will: 保持当前分支\n"
    "```"
)

FRAGO_ASK_TOOL_OUTPUT = json.dumps(
    {
        "frago_ui_component": "decision-card",
        "kind": "single-choice",
        "question": "选择部署目标环境？",
        "options": [
            {"key": "A", "label": "生产环境", "will": "部署至线上"},
            {"key": "B", "label": "预发环境", "will": "部署至预发"},
        ],
    },
    ensure_ascii=False,
)


def _rec(
    seq: int,
    kind: str,
    payload: dict[str, Any],
    *,
    group_id: str | None = None,
    agent_path: list[str] | None = None,
    ts: int | None = None,
) -> UnifiedRecord:
    return UnifiedRecord(
        id=f"rec-{seq}",
        session_id=CC_SID,
        group_id=group_id,
        seq=seq,
        # 默认步长 1 秒：正常工具流的间隔，绝不触发静默切分。要构造长静默跨段的用例
        # 显式传 `ts`，免得靠累加默认步长去猜。
        ts=ts if ts is not None else 1_700_000_000_000 + seq * 1000,
        kind=kind,  # type: ignore[arg-type]
        agent_path=agent_path or [],
        payload=payload,
    )


def _normal_turn(turn_idx: int, base_seq: int) -> list[UnifiedRecord]:
    return [
        _rec(base_seq, "user.say", {"text": f"用户提问 {turn_idx}"}),
        _rec(
            base_seq + 1,
            "agent.say",
            {"text": f"普通回复 {turn_idx}"},
            group_id=f"grp-{turn_idx}",
        ),
    ]


def _hook_supplement_turn(turn_idx: int, base_seq: int) -> list[UnifiedRecord]:
    return [
        _rec(
            base_seq,
            "context.inject",
            {"source": "hook", "body": f"Stop hook 补充要求 {turn_idx}"},
        ),
        _rec(
            base_seq + 1,
            "agent.say",
            {"text": f"根据 hook 补充的说明 {turn_idx}"},
            group_id=f"grp-hook-{turn_idx}",
        ),
    ]


@pytest.fixture(autouse=True)
def isolated_queue_env(tmp_path, monkeypatch):
    workbench_queue.reset_runtime_state()
    monkeypatch.setattr(workbench_queue, "_sender_override", None)
    monkeypatch.setattr(
        session_observer,
        "session_dir",
        lambda sid, family: tmp_path / "sessions" / family / sid,
    )
    monkeypatch.setattr(record_reader, "detect_family", lambda _sid: "claude-code")
    yield tmp_path
    workbench_queue.reset_runtime_state()


@pytest.fixture
def client():
    from frago.server.app import create_app

    return TestClient(create_app(), base_url="http://127.0.0.1:8093", client=("127.0.0.1", 50000))


class TestTailTurnsInteractiveCardCheck:
    """验证仅看最后一轮实际内容（如 assistant response 文本）的交互卡门控逻辑。"""

    def test_no_card_in_last_turn_allows_injection(self):
        records: list[UnifiedRecord] = []
        for i in range(6):
            records.extend(_normal_turn(i, i * 10))
        assert workbench_queue.has_interactive_card_in_tail_turns(records) is False
        assert workbench_queue.detect_stop_turn_id(records) == "rec-51"

    def test_card_in_last_turn_blocks_injection(self):
        """当交互卡出现在最后一轮（end）时，阻断自动注入。"""
        records: list[UnifiedRecord] = [
            _rec(1, "user.say", {"text": "帮我准备发布"}),
            _rec(2, "agent.say", {"text": DECISION_FENCE}, group_id="grp-card"),
        ]
        turns = workbench_queue.segment_main_turns(records)
        assert len(turns) == 1
        assert workbench_queue.has_interactive_card_in_tail_turns(records) is True

    def test_frago_ask_tool_result_in_last_turn_blocks(self):
        """`frago ask` 产出的 tool.result 交互卡与收尾回复同属最后一轮时，阻断注入。"""
        records: list[UnifiedRecord] = [
            _rec(1, "user.say", {"text": "部署到哪里？"}),
            _rec(2, "tool.call", {"tool": "ask"}, group_id="grp-ask"),
            _rec(
                3,
                "tool.result",
                {"status": "ok", "body": FRAGO_ASK_TOOL_OUTPUT},
                group_id="grp-ask",
            ),
            _rec(4, "agent.say", {"text": "请在上方卡片选择环境"}, group_id="grp-ask"),
        ]
        turns = workbench_queue.segment_main_turns(records)
        assert len(turns) == 1
        assert workbench_queue.has_interactive_card_in_tail_turns(records) is True

    def test_card_in_previous_turn_no_longer_blocks_when_last_turn_has_substantive_response(self):
        """当交互卡在上一轮（end-1），而最后一轮（end）已经是新的实际 assistant response 文本时，不再阻断。"""
        records: list[UnifiedRecord] = [
            _rec(1, "user.say", {"text": "帮我准备发布"}),
            _rec(2, "agent.say", {"text": DECISION_FENCE}, group_id="grp-card"),
            *_normal_turn(1, 10),
        ]
        turns = workbench_queue.segment_main_turns(records)
        assert len(turns) == 2
        assert workbench_queue.has_interactive_card_in_tail_turns(records) is False

    def test_empty_agent_say_does_not_count_as_substantive_last_turn(self):
        """若末尾只有空文本的 agent.say（无人类答复），不构成实际内容轮次，最后一轮仍为含交互卡的那一轮。"""
        records: list[UnifiedRecord] = [
            _rec(1, "user.say", {"text": "帮我准备发布"}),
            _rec(2, "agent.say", {"text": DECISION_FENCE}, group_id="grp-card"),
            _rec(3, "agent.say", {"text": "   "}, group_id="grp-empty"),
        ]
        turns = workbench_queue.segment_main_turns(records)
        assert len(turns) == 1
        assert workbench_queue.has_interactive_card_in_tail_turns(records) is True
        assert workbench_queue.detect_stop_turn_id(records) is None

    def test_answered_card_before_assistant_reply_clears_immediately_during_7s_gap(self):
        """PM-RELEASE-20261221-ANSWERED-CARD-STATUS-1：答复落盘至助手吐出首句正文间的空窗内，立即清除未答卡阻塞并与列表侧同源。"""
        from frago.server.services import session_observer

        records: list[UnifiedRecord] = [
            _rec(1, "user.say", {"text": "请评估新建任务弹窗刷新修复方案"}),
            _rec(2, "agent.say", {"text": DECISION_FENCE}, group_id="grp-card"),
            _rec(3, "user.say", {"text": "【answer】A · 立即发布 —— 推送并打标签"}),
            _rec(4, "agent.think", {"text": "用户已确认方案 A，准备开始执行..."}, group_id="grp-next"),
        ]
        # 纯 user.say + agent.think 尚未构成新有效轮次，但队列侧与列表侧必须同时立即返回 False
        assert len(workbench_queue.segment_main_turns(records)) == 1
        assert workbench_queue.has_interactive_card_in_tail_turns(records) is False
        assert session_observer.records_have_trailing_unanswered_card(records) is False

    def test_human_plain_reply_after_card_clears_immediately_while_command_and_subagent_do_not(self):
        """卡片后出现主会话非命令人类发言立即清零；命令型 user.say 与子代理记录不得误清未答卡。"""
        # 1. 普通主会话人类追问/改指令（尚未等到新 agent.say）-> 立即返回 False
        plain_reply_records: list[UnifiedRecord] = [
            _rec(1, "user.say", {"text": "帮我准备发布"}),
            _rec(2, "agent.say", {"text": DECISION_FENCE}, group_id="grp-card"),
            _rec(3, "user.say", {"text": "先别发布，改一下方案"}),
            _rec(4, "agent.say", {"text": "   "}, group_id="grp-empty"),
        ]
        assert workbench_queue.has_interactive_card_in_tail_turns(plain_reply_records) is False

        # 2. 命令型 user.say（payload.command 为真）-> 不应清除未答卡
        command_records: list[UnifiedRecord] = [
            _rec(1, "user.say", {"text": "帮我准备发布"}),
            _rec(2, "agent.say", {"text": DECISION_FENCE}, group_id="grp-card"),
            _rec(3, "user.say", {"text": "/status", "command": "/status"}),
        ]
        assert workbench_queue.has_interactive_card_in_tail_turns(command_records) is True

        # 3. 子代理路径上的 user.say（agent_path 非空）-> 不应清除主会话未答卡
        subagent_reply = UnifiedRecord(
            id="rec-sub-3",
            session_id="00a02979-7eb4-5c70-94ae-867c8281e3f6",
            group_id=None,
            seq=3,
            ts=1_700_000_003_000,
            kind="user.say",
            agent_path=["subagent-1"],
            payload={"text": "【answer】A"},
        )
        subagent_records: list[UnifiedRecord] = [
            _rec(1, "user.say", {"text": "帮我准备发布"}),
            _rec(2, "agent.say", {"text": DECISION_FENCE}, group_id="grp-card"),
            subagent_reply,
        ]
        assert workbench_queue.has_interactive_card_in_tail_turns(subagent_records) is True

    def test_card_answered_by_human_no_longer_blocks(self):
        """若交互卡已被人类通过【answer】回复确认，后续 stop 轮次不再被该旧卡阻断。"""
        records: list[UnifiedRecord] = [
            _rec(1, "user.say", {"text": "帮我准备发布"}),
            _rec(2, "agent.say", {"text": DECISION_FENCE}, group_id="grp-card"),
            _rec(3, "user.say", {"text": "【answer】A · 立即发布 —— 推送并打标签"}),
            _rec(4, "agent.say", {"text": "好的，已完成发布。"}, group_id="grp-done"),
        ]
        assert workbench_queue.has_interactive_card_in_tail_turns(records) is False


class TestCommandEchoCardIsNotLiveCard:
    """命令回显里的卡片 JSON 不是「等着人点选」的卡，不得关死投递闸门。

    现场依据：会话 82474813 中一条 CLI 校验命令的输出里带测试样例卡片 JSON，
    被旧判定算成待答卡片，把两条回传压了 3 小时 55 分（2026-11-13）。
    """

    CLI_ECHO_BODY = (
        "Created At: 2026-11-13T12:19:27+08:00\n"
        "Command exited with code 0.\n\n"
        "Command output:\n"
        "frago 82135 ... python -m frago.session.async_dispatch --job-file ...\n"
        "=== CLI VALID TEST ===\n"
        + FRAGO_ASK_TOOL_OUTPUT
    )

    def test_bash_echo_with_card_json_does_not_block(self):
        """复合 shell 命令（含 `=== CLI VALID TEST ===`）回显卡片 JSON 时，不阻断注入。"""
        records: list[UnifiedRecord] = [
            _rec(1, "user.say", {"text": "核验修复结果"}),
            _rec(
                2,
                "tool.call",
                {
                    "tool_name": "run_command",
                    "call_id": "c1",
                    "args": {
                        "CommandLine": 'ls -la /tmp && echo "=== CLI VALID TEST ===" && frago app ask single-choice -q "测试"'
                    },
                },
                group_id="grp-run",
            ),
            _rec(
                3,
                "tool.result",
                {"status": "ok", "call_id": "c1", "body": self.CLI_ECHO_BODY},
                group_id="grp-run",
            ),
            _rec(4, "agent.say", {"text": "核验完成，测试全过。"}, group_id="grp-run"),
        ]
        assert workbench_queue.record_has_interactive_card(records[2], records) is False
        assert workbench_queue.has_interactive_card_in_tail_turns(records) is False

    def test_standalone_ask_still_blocks(self):
        """独立 `frago app ask` 调用产出的卡片仍算待答卡片，照常阻断。"""
        records: list[UnifiedRecord] = [
            _rec(1, "user.say", {"text": "怎么收尾？"}),
            _rec(
                2,
                "tool.call",
                {
                    "tool_name": "run_command",
                    "call_id": "c2",
                    "args": {
                        "CommandLine": 'frago app ask single-choice -q "接下来如何收尾？" -o "A|提交|推送"'
                    },
                },
                group_id="grp-ask2",
            ),
            _rec(
                3,
                "tool.result",
                {"status": "ok", "call_id": "c2", "body": FRAGO_ASK_TOOL_OUTPUT},
                group_id="grp-ask2",
            ),
            _rec(4, "agent.say", {"text": "请点选上方卡片"}, group_id="grp-ask2"),
        ]
        assert workbench_queue.record_has_interactive_card(records[2], records) is True
        assert workbench_queue.has_interactive_card_in_tail_turns(records) is True

    def test_compound_cd_and_env_prefix_standalone_ask_blocks(self):
        """`cd /repo && frago app ask ...` 与外层引号 + `VAR=1` 等串联命令必须判定为真挂卡锁死投递。"""
        for cmd in (
            'cd /repo && frago app ask single-choice -q "选一项" -o "A|继续|执行"',
            'export FOO=bar; VAR=1 "frago" app ask single-choice -q "确认?" -o "A|是|确认" || true',
            "uv run frago ask -q '下一步?' -o 'A|好|继续'",
        ):
            assert workbench_queue._is_standalone_ask_command(cmd) is True, cmd
            records: list[UnifiedRecord] = [
                _rec(1, "user.say", {"text": "执行步骤"}),
                _rec(
                    2,
                    "tool.call",
                    {"tool_name": "run_command", "call_id": "c-comp", "args": {"CommandLine": cmd}},
                    group_id="grp-comp",
                ),
                _rec(
                    3,
                    "tool.result",
                    {"status": "ok", "call_id": "c-comp", "body": FRAGO_ASK_TOOL_OUTPUT},
                    group_id="grp-comp",
                ),
                _rec(4, "agent.say", {"text": "请点选上方卡片"}, group_id="grp-comp"),
            ]
            assert workbench_queue.record_has_interactive_card(records[2], records) is True
            assert workbench_queue.has_interactive_card_in_tail_turns(records) is True

        # 管道命令与带回显/脚本脚手架的多语句仍不当作真实挂卡
        for non_ask_cmd in (
            "frago app ask single-choice -q x | cat",
            'echo "demo" && frago app ask -q "test"',
            'printf "hdr\\n" && frago app ask -q "test"',
            'python3 -c "print(1)" && frago app ask -q "test"',
            'node -e "console.log(1)" && frago app ask -q "test"',
            'rg foo /tmp && frago app ask -q "test"',
            'cat /tmp/a.txt && frago app ask -q "test"',
        ):
            assert workbench_queue._is_standalone_ask_command(non_ask_cmd) is False, non_ask_cmd

    def test_compound_agent_attach_then_ask_with_stdout_prefix_blocks(self):
        """AC-06 / P0-2：`frago agent attach ... && frago app ask ...` 伴随前置 stdout 行仍必须判定为真挂卡。"""
        cmd = (
            'frago agent attach --files \'["/tmp/a.md"]\' '
            '&& frago app ask single-choice "Q?" "A|a|x" "B|b|y"'
        )
        assert workbench_queue._is_standalone_ask_command(cmd) is True
        assert (
            workbench_queue._is_standalone_ask_command(
                "uv run --project /Users/frago/Repos/frago frago app ask single-choice -q 'ok?' -o 'A|好|继续'"
            )
            is True
        )
        # 即使前序 `frago agent attach` 打印了常规标准输出，配对 tool.call 已确认为合法复合 ask，必须判为真卡片
        body_with_attach_stdout = "Attached 1 file: /tmp/a.md\n" + FRAGO_ASK_TOOL_OUTPUT
        records: list[UnifiedRecord] = [
            _rec(1, "user.say", {"text": "交付报告并请我确认"}),
            _rec(
                2,
                "tool.call",
                {"tool_name": "run_command", "call_id": "c-attach-ask", "args": {"CommandLine": cmd}},
                group_id="grp-attach-ask",
            ),
            _rec(
                3,
                "tool.result",
                {"status": "ok", "call_id": "c-attach-ask", "body": body_with_attach_stdout},
                group_id="grp-attach-ask",
            ),
            _rec(4, "agent.say", {"text": "报告已附在上方，请点选决策卡。"}, group_id="grp-attach-ask"),
        ]
        assert workbench_queue.record_has_interactive_card(records[2], records) is True
        assert workbench_queue.has_interactive_card_in_tail_turns(records) is True
        # 未配对 tool.call 的孤立非裸回显正文依然被保守拒绝
        assert workbench_queue.record_has_interactive_card(records[2], None) is False

    def test_enqueue_rejects_async_callback_envelope(self):
        """Option A 物理分轨硬闸：workbench_queue.enqueue 严禁收容异步回执信封。"""
        with pytest.raises(workbench_queue.QueueError):
            workbench_queue.enqueue(
                CC_SID,
                text='<frago-async-callback job_id="disp-1">done</frago-async-callback>',
                prompt='<frago-async-callback job_id="disp-1">done</frago-async-callback>',
                job_id="disp-1",
            )
        with pytest.raises(workbench_queue.QueueError):
            workbench_queue.enqueue(
                CC_SID,
                text="normal",
                prompt='<frago-async-callbacks count="1">batch</frago-async-callbacks>',
            )
        assert workbench_queue.list_queue(CC_SID) == []

    def test_ask_with_help_flag_does_not_block(self):
        """带 `--help` 的 ask 调用只是在查用法，不算挂卡。"""
        records: list[UnifiedRecord] = [
            _rec(1, "user.say", {"text": "看看用法"}),
            _rec(
                2,
                "tool.call",
                {
                    "tool_name": "run_command",
                    "call_id": "c3",
                    "args": {"CommandLine": "frago app ask --help"},
                },
                group_id="grp-help",
            ),
            _rec(
                3,
                "tool.result",
                {"status": "ok", "call_id": "c3", "body": FRAGO_ASK_TOOL_OUTPUT},
                group_id="grp-help",
            ),
            _rec(4, "agent.say", {"text": "用法如上。"}, group_id="grp-help"),
        ]
        assert workbench_queue.record_has_interactive_card(records[2], records) is False

    def test_agent_say_fenced_example_json_does_not_block(self):
        """`agent.say` 里用 Markdown 代码围栏贴出的示例卡片 JSON 不算待答卡片。"""
        records: list[UnifiedRecord] = [
            _rec(1, "user.say", {"text": "给我看看卡片 JSON 长什么样"}),
            _rec(
                2,
                "agent.say",
                {"text": "示例长这样：\n\n```json\n" + FRAGO_ASK_TOOL_OUTPUT + "\n```\n"},
                group_id="grp-doc",
            ),
        ]
        assert workbench_queue.record_has_interactive_card(records[1], records) is False
        assert workbench_queue.has_interactive_card_in_tail_turns(records) is False

    def test_agent_say_unfenced_component_json_still_blocks(self):
        """非围栏的组件 JSON 仍按真卡片处理（`frago ask` 直接挂在回复正文里的形态）。"""
        records: list[UnifiedRecord] = [
            _rec(1, "user.say", {"text": "选一个环境"}),
            _rec(2, "agent.say", {"text": FRAGO_ASK_TOOL_OUTPUT}, group_id="grp-live"),
        ]
        assert workbench_queue.record_has_interactive_card(records[1], records) is True
        assert workbench_queue.has_interactive_card_in_tail_turns(records) is True

    def test_fence_card_still_recognized(self):
        """`answer-needed-by-human` 围栏块是真卡片，必须继续识别。"""
        records: list[UnifiedRecord] = [
            _rec(1, "user.say", {"text": "帮我准备发布"}),
            _rec(2, "agent.say", {"text": DECISION_FENCE}, group_id="grp-fence"),
        ]
        assert workbench_queue.record_has_interactive_card(records[1], records) is True


class TestLongTurnSilenceSegmentation:
    """长单轮按静默时长与定时唤醒边界切分，避免一个巨型末轮把闸门关死。

    现场依据：会话 82474813 从 11:38 到 15:42 全程无人类发言，被算成同一个轮次（整场 479 条
    记录只切出 2 轮，末轮横跨 4 小时），轮内一次误判关死到最后（2026-11-13）。
    """

    BASE_MS = 1_700_000_000_000

    def test_silent_gap_splits_long_turn_and_unblocks(self):
        """早先段有卡片、跨过长静默后产生新的实质回复（中间无人发言）时，不再被旧卡卡死。"""
        records: list[UnifiedRecord] = [
            _rec(1, "user.say", {"text": "帮我准备发布"}),
            _rec(2, "agent.say", {"text": DECISION_FENCE}, group_id="grp-old"),
            # 静默 10 分钟后，agent 自己接着干活（没有人类发言）
            _rec(
                3,
                "agent.say",
                {"text": "定时自查：Worker 仍在跑，继续等待。"},
                group_id="grp-new",
                ts=self.BASE_MS + 10 * 60 * 1000,
            ),
        ]
        assert len(workbench_queue.segment_main_turns(records)) == 2
        assert workbench_queue.has_interactive_card_in_tail_turns(records) is False

    def test_normal_tool_flow_is_not_split(self):
        """默认 1 秒步长的正常工具流不得被静默阈值误切。"""
        records: list[UnifiedRecord] = [
            _rec(1, "user.say", {"text": "跑一下测试"}),
            _rec(2, "tool.call", {"tool_name": "run_command"}, group_id="grp-flow"),
            _rec(3, "tool.result", {"status": "ok", "body": "全部通过"}, group_id="grp-flow"),
            _rec(4, "agent.say", {"text": "测试全过。"}, group_id="grp-flow"),
        ]
        assert len(workbench_queue.segment_main_turns(records)) == 1

    def test_card_followed_by_empty_reply_still_blocks(self):
        """卡片之后紧跟空回复不构成新轮，闸门继续拦（保留既有保护）。"""
        records: list[UnifiedRecord] = [
            _rec(1, "user.say", {"text": "帮我准备发布"}),
            _rec(2, "agent.say", {"text": DECISION_FENCE}, group_id="grp-card"),
            _rec(
                3,
                "agent.say",
                {"text": "   "},
                group_id="grp-empty",
                ts=self.BASE_MS + 10 * 60 * 1000,
            ),
        ]
        assert workbench_queue.has_interactive_card_in_tail_turns(records) is True

    def test_async_wakeup_boundary_splits_without_human_speech(self):
        """无人发言时，定时唤醒开启新一轮自查，早先轮里的卡不再锁死队列。

        这一场刻意复刻事故现场的形状：同一次派发里所有记录 ``group_id`` 相同、每一轮自查
        都有 ``agent.say`` 回复——只按 group 或只看「有没有说过话」都切不开，能切开它的
        只有定时唤醒这条边界。
        """
        records: list[UnifiedRecord] = [
            _rec(1, "user.say", {"text": "派发 Worker 后自查"}),
            # 第 1 轮自查：挂定时器、读状态、回复。这一轮里还挂了一张真卡。
            _rec(
                2,
                "tool.call",
                {"tool_name": "schedule_wakeup", "tool_family": "schedule"},
                group_id="grp-same",
            ),
            _rec(3, "tool.call", {"tool": "ask"}, group_id="grp-same"),
            _rec(
                4,
                "tool.result",
                {"status": "ok", "body": FRAGO_ASK_TOOL_OUTPUT},
                group_id="grp-same",
            ),
            _rec(5, "agent.say", {"text": "已挂好定时器，等下次自查。"}, group_id="grp-same"),
            # 第 2 轮自查：定时唤醒、读状态、回复。没有人类发言，group 也没变。
            _rec(
                6,
                "tool.call",
                {"tool_name": "schedule_wakeup", "tool_family": "schedule"},
                group_id="grp-same",
            ),
            _rec(7, "tool.result", {"status": "ok", "body": "Worker 仍在跑"}, group_id="grp-same"),
            _rec(8, "agent.say", {"text": "Worker 仍在跑，继续等。"}, group_id="grp-same"),
        ]
        turns = workbench_queue.segment_main_turns(records)
        assert len(turns) == 2
        # 末轮已是第 2 轮自查，早先那张卡不再把闸门关死
        assert workbench_queue.has_interactive_card_in_tail_turns(records) is False

    def test_real_ask_card_still_blocks_within_same_turn(self):
        """真实 `frago ask` 卡片与同轮收尾回复仍照常拦（保留既有保护）。"""
        records: list[UnifiedRecord] = [
            _rec(1, "user.say", {"text": "部署到哪里？"}),
            _rec(2, "tool.call", {"tool": "ask"}, group_id="grp-ask"),
            _rec(
                3,
                "tool.result",
                {"status": "ok", "body": FRAGO_ASK_TOOL_OUTPUT},
                group_id="grp-ask",
            ),
            _rec(4, "agent.say", {"text": "请在上方卡片选择环境"}, group_id="grp-ask"),
        ]
        assert workbench_queue.has_interactive_card_in_tail_turns(records) is True


class TestQueueAutoInjectionAndRoutes:
    """验证队列持久化、FIFO 弹出、忙时不注入、stop 且无卡时自动注入最早一条。"""

    def test_fifo_pop_and_auto_inject_one_per_stop_turn(self, monkeypatch):
        injected: list[tuple[str, str]] = []
        monkeypatch.setattr(
            workbench_queue,
            "_sender_override",
            lambda sid, prompt, _cwd: injected.append((sid, prompt)),
        )
        busy_state = {"busy": True}
        monkeypatch.setattr(workbench_queue, "is_session_busy", lambda _sid: busy_state["busy"])

        records: list[UnifiedRecord] = _normal_turn(1, 10)
        monkeypatch.setattr(
            record_reader, "read_records", lambda *_a, **_k: list(records)
        )

        # 1. 会话执行中入队两条消息：只堆积，不注入
        workbench_queue.enqueue(CC_SID, text="第一条排队消息", prompt="第一条排队消息")
        workbench_queue.enqueue(CC_SID, text="第二条排队消息", prompt="第二条排队消息")
        assert len(workbench_queue.list_queue(CC_SID)) == 2

        res_busy = workbench_queue.try_auto_inject(CC_SID, sync=True)
        assert res_busy["injected"] is False
        assert res_busy["reason"] == "not_stopped"
        assert injected == []
        assert len(workbench_queue.list_queue(CC_SID)) == 2

        # 2. 会话 stop 且 [end, end-5] 无交互卡：自动注入最早的第一条，并从队列删除
        busy_state["busy"] = False
        res_stop_1 = workbench_queue.try_auto_inject(CC_SID, sync=True)
        assert res_stop_1["injected"] is True
        assert res_stop_1["item"]["text"] == "第一条排队消息"
        assert injected == [(CC_SID, "第一条排队消息")]
        remaining = workbench_queue.list_queue(CC_SID)
        assert [it["text"] for it in remaining] == ["第二条排队消息"]

        # 3. 同一轮 stop 不会把第二条也连着弹出去（必须等第一条执行完产生新的 stop 轮次）
        res_same_turn = workbench_queue.try_auto_inject(CC_SID, sync=True)
        assert res_same_turn["injected"] is False
        assert res_same_turn["reason"] == "already_injected_for_turn"
        assert len(workbench_queue.list_queue(CC_SID)) == 1

        # 4. 第一条消息跑完并出现新的 stop 轮次（无交互卡）：自动注入第二条，队列清空
        records.extend(_normal_turn(2, 20))
        res_stop_2 = workbench_queue.try_auto_inject(CC_SID, sync=True)
        assert res_stop_2["injected"] is True
        assert res_stop_2["item"]["text"] == "第二条排队消息"
        assert [p for _, p in injected] == ["第一条排队消息", "第二条排队消息"]
        assert workbench_queue.list_queue(CC_SID) == []

    def test_queue_rest_endpoints_enqueue_delete_reorder_and_drain(
        self, client, monkeypatch
    ):
        injected: list[str] = []
        monkeypatch.setattr(
            workbench_queue,
            "_sender_override",
            lambda _sid, prompt, _cwd: injected.append(prompt),
        )
        monkeypatch.setattr(workbench_queue, "is_session_busy", lambda _sid: False)

        # 先构造最后一轮存在交互卡的记录：此时 drain 不应注入
        records_with_card: list[UnifiedRecord] = [
            _rec(1, "user.say", {"text": "请处理"}),
            _rec(2, "agent.say", {"text": DECISION_FENCE}, group_id="g1"),
        ]
        current_records = {"data": records_with_card}
        monkeypatch.setattr(
            record_reader, "read_records", lambda *_a, **_k: list(current_records["data"])
        )

        r1 = client.post(
            f"/api/workbench/sessions/{CC_SID}/queue",
            json={"text": "消息甲"},
        )
        assert r1.status_code == 200
        r2 = client.post(
            f"/api/workbench/sessions/{CC_SID}/queue",
            json={"text": "消息乙"},
        )
        assert r2.status_code == 200
        r3 = client.post(
            f"/api/workbench/sessions/{CC_SID}/queue",
            json={"text": "消息丙"},
        )
        assert r3.status_code == 200

        q_get = client.get(f"/api/workbench/sessions/{CC_SID}/queue").json()
        assert [it["text"] for it in q_get["items"]] == ["消息甲", "消息乙", "消息丙"]
        assert q_get["blocked_by_card"] is True
        assert q_get["can_inject"] is False

        # 删除中间那条「消息乙」
        second_id = q_get["items"][1]["id"]
        q_del = client.delete(
            f"/api/workbench/sessions/{CC_SID}/queue/{second_id}"
        ).json()
        assert [it["text"] for it in q_del["items"]] == ["消息甲", "消息丙"]

        # 重排：把「消息丙」移到最前
        ids = [it["id"] for it in q_del["items"]]
        q_reorder = client.put(
            f"/api/workbench/sessions/{CC_SID}/queue",
            json={"item_ids": [ids[1], ids[0]]},
        ).json()
        assert [it["text"] for it in q_reorder["items"]] == ["消息丙", "消息甲"]

        # 此时 [end, end-5] 有交互卡，drain 不会注入
        drain_blocked = client.post(
            f"/api/workbench/sessions/{CC_SID}/queue/drain"
        ).json()
        assert drain_blocked["injected"] is False
        assert drain_blocked["reason"] == "blocked_by_card"
        assert len(drain_blocked["items"]) == 2
        assert injected == []

        # 当记录变为无交互卡的 stop 轮次后，drain 自动注入队首「消息丙」并从队列移除
        current_records["data"] = _normal_turn(1, 100)
        drain_ok = client.post(
            f"/api/workbench/sessions/{CC_SID}/queue/drain"
        ).json()
        assert drain_ok["injected"] is True
        assert drain_ok["item"]["text"] == "消息丙"
        assert [it["text"] for it in drain_ok["items"]] == ["消息甲"]

    def test_schedule_auto_inject_retries_across_stop_hook_window(self, monkeypatch):
        """复现并回归：_on_turn_complete 触发时 Stop hook 尚在运行（not_stopped），
        后台退避重试应在 Stop hook 结束后自动完成注入，无需用户切回会话。
        """
        import time

        injected: list[tuple[str, str]] = []
        monkeypatch.setattr(
            workbench_queue,
            "_sender_override",
            lambda sid, prompt, _cwd: injected.append((sid, prompt)),
        )
        # 前两次检查模拟 Stop hook 仍在忙碌，第三次检查起变为空闲
        checks = {"count": 0}

        def fake_busy(_sid: str) -> bool:
            checks["count"] += 1
            return checks["count"] <= 2

        monkeypatch.setattr(workbench_queue, "is_session_busy", fake_busy)
        monkeypatch.setattr(
            record_reader, "read_records", lambda *_a, **_k: _normal_turn(1, 10)
        )

        workbench_queue.enqueue(CC_SID, text="后台自动触发的下一项任务", prompt="后台自动触发的下一项任务")
        workbench_queue.schedule_auto_inject_after_settle(
            CC_SID, delay_s=0.01, retry_delay_s=0.02, max_retries=5
        )

        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline and not injected:
            time.sleep(0.01)

        assert checks["count"] >= 3
        assert injected == [(CC_SID, "后台自动触发的下一项任务")]
        assert workbench_queue.list_queue(CC_SID) == []

    def test_patrol_active_queues_discovers_and_injects_background_session(
        self, monkeypatch
    ):
        """未打开详情页或服务重启前已入队的后台会话，patrol_active_queues 应自动发现并注入。"""
        injected: list[tuple[str, str]] = []
        monkeypatch.setattr(
            workbench_queue,
            "_sender_override",
            lambda sid, prompt, _cwd: injected.append((sid, prompt)),
        )
        monkeypatch.setattr(workbench_queue, "is_session_busy", lambda _sid: False)
        monkeypatch.setattr(
            record_reader, "read_records", lambda *_a, **_k: _normal_turn(1, 10)
        )

        workbench_queue.enqueue(CC_SID, text="后台巡检任务", prompt="后台巡检任务")
        # 模拟服务刚重启、内存态尚未登记但落盘文件存在
        with workbench_queue._locks_guard:
            workbench_queue._queued_sessions.clear()
            workbench_queue._seeded_from_disk = False

        injected_sids = workbench_queue.patrol_active_queues(sync=True)
        assert injected_sids == [CC_SID]
        assert injected == [(CC_SID, "后台巡检任务")]
        assert workbench_queue.list_queue(CC_SID) == []

    def test_cross_process_state_and_inject_lock_prevent_duplicate_injection_for_same_turn(
        self, monkeypatch
    ):
        """回归（disp-0c1150941a47 / disp-580a86cdc45c 并发回投）：两个独立 OS 子进程在毫秒级窗口内
        先后调用 try_auto_inject 时，持久化状态文件 workbench-queue-state.json 与非阻塞排他锁
        workbench-inject.lock 必须阻止第二个进程对同一 stop_turn_id 重复弹出或并发敲入终端。
        """
        injected: list[tuple[str, str]] = []
        monkeypatch.setattr(
            workbench_queue,
            "_sender_override",
            lambda sid, prompt, _cwd: injected.append((sid, prompt)),
        )
        monkeypatch.setattr(workbench_queue, "is_session_busy", lambda _sid: False)

        records: list[UnifiedRecord] = _normal_turn(1, 10)
        monkeypatch.setattr(
            record_reader, "read_records", lambda *_a, **_k: list(records)
        )

        workbench_queue.enqueue(CC_SID, text="进程1回传报文", prompt="进程1回传报文")
        workbench_queue.enqueue(CC_SID, text="进程2回传报文", prompt="进程2回传报文")

        # 1. 进程 1 完成注入：写入 workbench-queue-state.json 的 last_injected_turn
        res_p1 = workbench_queue.try_auto_inject(CC_SID, sync=True)
        assert res_p1["injected"] is True
        assert res_p1["item"]["text"] == "进程1回传报文"

        # 2. 模拟独立子进程 2：清空当前进程内存中的 _last_injected_turn 与 _injecting_sessions
        workbench_queue._last_injected_turn.clear()
        workbench_queue._injecting_sessions.clear()

        # 子进程 2 尝试在同一 stop_turn_id 下注入：由于磁盘 workbench-queue-state.json 已记录该轮，被拦截
        res_p2 = workbench_queue.try_auto_inject(CC_SID, sync=True)
        assert res_p2["injected"] is False
        assert res_p2["reason"] == "already_injected_for_turn"
        assert [it["text"] for it in workbench_queue.list_queue(CC_SID)] == ["进程2回传报文"]

        # 3. 模拟新一轮 stop 轮次出现，但另一进程正持有 workbench-inject.lock 正在敲终端
        records.extend(_normal_turn(2, 20))
        with workbench_queue.cross_process_inject_guard(CC_SID) as acquired:
            assert acquired is True
            # 锁被占用期间再次 acquire 返回 False
            with workbench_queue.cross_process_inject_guard(CC_SID) as nested_acquired:
                assert nested_acquired is False
            res_locked = workbench_queue.try_auto_inject(CC_SID, sync=True)
            assert res_locked["injected"] is False
            assert res_locked["reason"] == "not_stopped"
            assert [it["text"] for it in workbench_queue.list_queue(CC_SID)] == ["进程2回传报文"]

        # 4. 跨进程注入锁释放后，下一轮可正常弹出并注入
        res_unlocked = workbench_queue.try_auto_inject(CC_SID, sync=True)
        assert res_unlocked["injected"] is True
        assert res_unlocked["item"]["text"] == "进程2回传报文"
        assert workbench_queue.list_queue(CC_SID) == []

    def test_is_session_busy_handles_none_verdict_and_logs_warning_on_real_exception(
        self, tmp_path, monkeypatch, caplog
    ):
        """回归（75d51ed1 次因）：各内核 latest_turn / evaluate_file 返回 None 时不得抛 AttributeError；
        窗格真忙时仍由窗格探针拦住；真实运行时异常必须以 WARNING 级别记录而不得被 DEBUG 吞没。
        """
        import logging
        from types import SimpleNamespace

        from frago.server.services import tmux_sessions_service as tsvc
        from frago.server.services import ui_session_runner as usr
        from frago.session import (
            agy_store,
            codex_store,
            coreagent_store,
            opencode_store,
            transcript_completion,
        )
        from frago.session.adapters import claude_code_records

        dummy_file = tmp_path / "dummy.jsonl"
        dummy_file.write_text("{}\n", encoding="utf-8")

        monkeypatch.setattr(
            usr,
            "get_runner",
            lambda: SimpleNamespace(_pool=SimpleNamespace(peek=lambda _sid: None)),
        )
        link_busy = {"value": False}
        monkeypatch.setattr(
            tsvc,
            "find_for_session",
            lambda _sid: SimpleNamespace(busy=link_busy["value"]),
        )

        # 1. agy / codex / opencode / claude-code / coreagent 返回 None 时均不抛 AttributeError（无 WARNING）
        monkeypatch.setattr(agy_store, "latest_turn", lambda _sid: None)
        monkeypatch.setattr(codex_store, "find_rollout", lambda _sid: dummy_file)
        monkeypatch.setattr(codex_store, "latest_turn", lambda _sid: None)
        monkeypatch.setattr(opencode_store, "latest_turn", lambda _sid: None)
        monkeypatch.setattr(claude_code_records, "find_session_file", lambda _sid: dummy_file)
        monkeypatch.setattr(coreagent_store, "find_session_file", lambda _sid: dummy_file)
        monkeypatch.setattr(transcript_completion, "evaluate_file", lambda _p: None)
        monkeypatch.setattr(
            "frago.server.services.coreagent_runner.busy", lambda _sid: False
        )

        caplog.set_level(logging.WARNING, logger=workbench_queue.logger.name)
        for fam in ("agy", "codex", "opencode", "claude-code", "coreagent"):
            monkeypatch.setattr(record_reader, "detect_family", lambda _sid, f=fam: f)
            caplog.clear()
            assert workbench_queue.is_session_busy(f"sid-{fam}") is False
            assert not any("检查转录完成态失败" in rec.message for rec in caplog.records)

        # 2. agy 转录返回 None 但 tmux 窗格真忙时，绝不误放行
        monkeypatch.setattr(record_reader, "detect_family", lambda _sid: "agy")
        link_busy["value"] = True
        assert workbench_queue.is_session_busy("sid-agy-busy") is True
        link_busy["value"] = False

        # 3. 真实异常以 WARNING 级别记录，不再被 DEBUG 静默吞掉
        def _boom(_sid: str):
            raise RuntimeError("simulated storage failure")

        monkeypatch.setattr(agy_store, "latest_turn", _boom)
        caplog.clear()
        assert workbench_queue.is_session_busy("sid-agy-err") is False
        warnings = [
            rec
            for rec in caplog.records
            if rec.levelno == logging.WARNING and "检查转录完成态失败" in rec.message
        ]
        assert len(warnings) == 1


class TestWedgedOntologyErrorUnlock:
    """Phase 2: 本体 error 收口后解锁队列与 CallbackInbox，且绝不重放卡死指令。"""

    def test_clear_wedged_inject_state_and_settled_error_unlocks_queue_and_callback_inbox(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        import os
        from types import SimpleNamespace

        from frago.server.services import callback_inbox_dispatcher, tmux_sessions_service
        from frago.session import service as session_service_mod
        from frago.session.service import SessionOntologyService
        from frago.session.store import SessionOntologyRecord, SessionOntologyStore

        monkeypatch.setenv("FRAGO_HOME", str(tmp_path))
        monkeypatch.setenv("FRAGO_SESSION_DIR", str(tmp_path / "sessions"))
        workbench_queue.reset_runtime_state()

        sid = "00a02979-7eb4-5c70-94ae-867c8281e3f6"
        qdir = tmp_path / "q"
        qdir.mkdir(parents=True)
        monkeypatch.setattr(workbench_queue, "queue_dir", lambda _sid: qdir)

        # 队列有一条后续待注入消息 + 残留死锁注入锁
        workbench_queue.enqueue(
            sid,
            text="queued next message",
            prompt="queued next message",
            auto_schedule=False,
        )
        st = workbench_queue._read_queue_state(qdir)
        st.update(
            {
                "injecting_pid": os.getpid(),
                "injecting_started_at_ms": 1_800_000_000_000,
                "inflight_item_id": "item-stuck",
                "inflight_job_id": "disp-stuck",
            }
        )
        workbench_queue._write_queue_state(qdir, st)

        # 清理注入锁后，不得把旧指令塞回队列
        workbench_queue.clear_wedged_inject_state(sid)
        after_st = workbench_queue._read_queue_state(qdir)
        assert "injecting_pid" not in after_st
        assert "inflight_item_id" not in after_st
        assert [it["text"] for it in workbench_queue.list_queue(sid)] == ["queued next message"]

        # 本体进入 error（updated_at=1000s），而旧转录末条为未闭合 tool.call（ts=900s < 1000s）
        store = SessionOntologyStore(
            tmp_path / "session-ontology-store.json",
            legacy_ledger_path=tmp_path / "agent-launches.json",
        )
        svc = SessionOntologyService(store=store)
        store.save(
            SessionOntologyRecord(
                session_id=sid,
                agent_kernel="claude",
                lifecycle_state="error",
                summary="wedged",
            )
        )
        saved_rec = store.get(sid)
        assert saved_rec is not None and saved_rec.updated_at is not None
        error_updated_at = int(saved_rec.updated_at)
        monkeypatch.setattr(session_service_mod, "get_default_session_service", lambda: svc)
        monkeypatch.setattr(
            "frago.server.services.ui_session_runner.get_runner",
            lambda: SimpleNamespace(_pool=SimpleNamespace(peek=lambda _s: None)),
        )
        # 即使冻结旧 tmux 窗格仍显示 busy、且旧转录未闭合，is_session_busy 必须放行
        monkeypatch.setattr(
            tmux_sessions_service,
            "find_for_session",
            lambda _s: SimpleNamespace(busy=True),
        )
        old_unclosed_records = [
            {
                "id": "u1",
                "session_id": sid,
                "seq": 1,
                "ts": (error_updated_at - 100) * 1000,
                "kind": "tool.call",
                "payload": {"name": "Bash"},
            }
        ]
        monkeypatch.setattr(
            "frago.session.record_reader.read_records",
            lambda _s, **_k: old_unclosed_records,
        )

        assert workbench_queue.is_session_busy(sid) is False
        q_state = workbench_queue.evaluate_queue_state(sid, records=old_unclosed_records)
        assert q_state["session_stopped"] is True
        assert str(q_state["stop_turn_id"]).startswith("error-settled:")
        assert q_state["can_inject"] is True

        # 队列有待处理人工消息时优先级为 human_queue_pending；人工队列出队后，CallbackInbox 不再被 not_stopped/session_busy 阻塞
        assert (
            callback_inbox_dispatcher.callback_inbox_blocked_reason(sid, records=old_unclosed_records)
            == "human_queue_pending"
        )
        popped = workbench_queue.pop_earliest(sid)
        assert popped is not None and popped["text"] == "queued next message"
        assert (
            callback_inbox_dispatcher.callback_inbox_blocked_reason(sid, records=old_unclosed_records)
            is None
        )

        # 一旦随后写入了更新的转录记录（ts > updated_at + 1s），不再视作旧 error 已收口
        newer_records = old_unclosed_records + [
            {
                "id": "u2",
                "session_id": sid,
                "seq": 2,
                "ts": (error_updated_at + 5) * 1000,
                "kind": "user.say",
                "payload": {"text": "resumed manually"},
            }
        ]
        assert workbench_queue._get_ontology_error_settled_ts(sid, records=newer_records) is None
        assert callback_inbox_dispatcher.callback_inbox_blocked_reason(sid, records=newer_records) == "not_stopped"

        workbench_queue.reset_runtime_state()


class TestCardAnswerAsyncEnqueue:
    """PM-RELEASE-20261204-EMPLOYEE-GRID-MODAL-FIX-1: 决策卡 wait=false 异步入队优先插队并自动解挂。"""

    def test_enqueue_prepend_puts_card_answer_before_existing_next_tasks(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        sid = "00a02979-7eb4-5c70-94ae-867c8281e3f7"
        qdir = tmp_path / "q"
        qdir.mkdir(parents=True)
        monkeypatch.setattr(workbench_queue, "queue_dir", lambda _sid: qdir)
        workbench_queue.reset_runtime_state()

        workbench_queue.enqueue(
            sid,
            text="后续任务 1",
            prompt="后续任务 1",
            auto_schedule=False,
        )
        workbench_queue.enqueue(
            sid,
            text="【answer】A",
            prompt="【answer】A",
            auto_schedule=False,
            prepend=True,
        )

        texts = [it["text"] for it in workbench_queue.list_queue(sid)]
        assert texts == ["【answer】A", "后续任务 1"]
        workbench_queue.reset_runtime_state()

    def test_session_send_enqueue_resumes_suspended_queue_for_card_answer(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        from types import SimpleNamespace

        from frago.server.services import session_send

        sid = "00a02979-7eb4-5c70-94ae-867c8281e3f8"
        qdir = tmp_path / "q"
        qdir.mkdir(parents=True)
        monkeypatch.setattr(workbench_queue, "queue_dir", lambda _sid: qdir)
        workbench_queue.reset_runtime_state()

        # 预设：队列中已有旧任务且处于挂起态
        workbench_queue.enqueue(
            sid,
            text="旧排队任务",
            prompt="旧排队任务",
            auto_schedule=False,
        )
        workbench_queue.suspend_queue(sid, block_reason="queue_suspended")
        assert workbench_queue.get_queue_control_state(sid)["queue_suspended"] is True

        scheduled: list[str] = []
        monkeypatch.setattr(
            workbench_queue,
            "schedule_auto_inject_after_settle",
            lambda s, **_kw: scheduled.append(s),
        )
        monkeypatch.setattr(
            session_send,
            "resolve_target",
            lambda _sid, cwd_hint=None: SimpleNamespace(
                is_new=False, family="agy", agent_type="agy", cwd=str(tmp_path)
            ),
        )

        hooks = session_send.build_session_send_runtime_hooks(
            prompt_override="【answer】A",
            raw_text="【answer】A",
            wait=False,
        )
        res = hooks["enqueue"](
            session_id=sid,
            message="【answer】A",
            block_reason="queue_suspended",
            queue_suspended=True,
        )

        assert res["status"] == "queued"
        assert res["queue_suspended"] is False
        assert workbench_queue.get_queue_control_state(sid)["queue_suspended"] is False
        assert [it["text"] for it in workbench_queue.list_queue(sid)] == ["【answer】A", "旧排队任务"]
        assert scheduled == [sid]
        workbench_queue.reset_runtime_state()

    def test_try_auto_inject_returns_not_stopped_when_head_is_card_answer_and_session_busy(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """队首为【answer】且会话尚未停稳时，不得错报 blocked_by_card 截断重试链；停稳后立即注入。"""
        sid = "00a02979-7eb4-5c70-94ae-867c8281e3f9"
        qdir = tmp_path / "q"
        qdir.mkdir(parents=True)
        monkeypatch.setattr(workbench_queue, "queue_dir", lambda _sid: qdir)
        workbench_queue.reset_runtime_state()

        busy_flag = {"busy": True}
        sent: list[str] = []
        monkeypatch.setattr(workbench_queue, "is_session_busy", lambda _sid: busy_flag["busy"])
        monkeypatch.setattr(
            workbench_queue,
            "_sender_override",
            lambda _sid, prompt, _cwd: sent.append(prompt) or True,
        )

        card_records = [
            _rec(1, "user.say", {"text": "做一下 Phase B 方案"}),
            _rec(
                2,
                "tool.result",
                {
                    "status": "ok",
                    "body": (
                        '{"frago_ui_component":"decision-card","kind":"single-choice",'
                        '"question":"选哪条推进路线？","options":[{"key":"A","label":"先打样","will":"只做 1 镜"}]}'
                    ),
                },
                group_id="g-card",
            ),
            _rec(3, "agent.say", {"text": "请拍板选择路线。"}, group_id="g-card"),
        ]

        # 1. 对照组：队首是普通任务时，仍返回 blocked_by_card
        workbench_queue.enqueue(sid, text="普通排队任务", prompt="普通排队任务", auto_schedule=False)
        res_normal = workbench_queue.try_auto_inject(sid, records=card_records, sync=True)
        assert res_normal["injected"] is False
        assert res_normal["reason"] == "blocked_by_card"
        assert res_normal["effective_blocked_by_card"] is True
        assert res_normal["head_is_card_answer"] is False

        # 2. 浮窗插入【answer】至队首：会话尚忙时必须报 not_stopped，不能报 blocked_by_card
        workbench_queue.enqueue(
            sid,
            text="【answer】A · 先打样 —— 只做 1 镜",
            prompt="【answer】A · 先打样 —— 只做 1 镜",
            auto_schedule=False,
            prepend=True,
        )
        res_busy = workbench_queue.try_auto_inject(sid, records=card_records, sync=True)
        assert res_busy["injected"] is False
        assert res_busy["reason"] == "not_stopped"
        assert res_busy["blocked_by_card"] is True
        assert res_busy["head_is_card_answer"] is True
        assert res_busy["effective_blocked_by_card"] is False
        assert res_busy["block_reason"] == "running"
        assert sent == []

        # 3. 会话停稳后，立即弹出并注入队首【answer】
        busy_flag["busy"] = False
        res_ready = workbench_queue.try_auto_inject(sid, records=card_records, sync=True)
        assert res_ready["injected"] is True
        assert res_ready["reason"] == "ok"
        assert sent == ["【answer】A · 先打样 —— 只做 1 镜"]
        assert [it["text"] for it in workbench_queue.list_queue(sid)] == ["普通排队任务"]
        workbench_queue.reset_runtime_state()


class TestDeadTerminalNotBlockedByStaleTranscript:
    """回归（f02b8bd8 假忙碌死锁）：终端已消失时，不得仅凭历史转录里未闭合后台任务锁死队列。"""

    def test_dead_tmux_with_pending_bg_tasks_is_not_busy_and_allows_auto_inject(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        from types import SimpleNamespace

        from frago.server.services import tmux_sessions_service as tsvc
        from frago.server.services import ui_session_runner as usr
        from frago.session import agy_store

        sid = "f02b8bd8-3d51-404d-adc0-9018bd991db5"
        qdir = tmp_path / "q"
        qdir.mkdir(parents=True)
        monkeypatch.setattr(workbench_queue, "queue_dir", lambda _sid: qdir)
        monkeypatch.setattr(record_reader, "detect_family", lambda _sid: "agy")
        monkeypatch.setattr(
            usr,
            "get_runner",
            lambda: SimpleNamespace(_pool=SimpleNamespace(peek=lambda _sid: None)),
        )
        # 模拟托管 tmux 终端已消失且本机无该会话存活进程
        monkeypatch.setattr(tsvc, "find_for_session", lambda _sid: None)
        monkeypatch.setattr(workbench_queue, "_is_session_physically_dead", lambda _sid: True)
        # 模拟 agy 转录末尾残留未闭合的异步后台任务
        monkeypatch.setattr(
            agy_store,
            "latest_turn",
            lambda _sid: SimpleNamespace(
                turn_id="0",
                done=False,
                text="",
                error=None,
                pending_bg_tasks=True,
                canceled=False,
                turn_outcome="running",
            ),
        )
        # 本体未收口（仍停在 running），验证即使没有本体 error 逃生阀也不会死锁
        monkeypatch.setattr(
            workbench_queue, "_get_ontology_error_settled_ts", lambda _sid, **_kw: None
        )
        workbench_queue.reset_runtime_state()

        # 1. is_session_busy 必须返回 False
        assert workbench_queue.is_session_busy(sid) is False

        # 2. 即使末尾只有工具调用记录（无 agent.say），evaluate_queue_state 也必须放行
        tool_only_records = [
            {"id": "ag34:tool", "kind": "tool.call", "payload": {"name": "run_command"}}
        ]
        state = workbench_queue.evaluate_queue_state(sid, records=tool_only_records)
        assert state["session_stopped"] is True
        assert state["can_inject"] is True
        assert state["block_reason"] is None

        # 3. 队列中的「进度？」必须能顺利出队并触发发送拉起终端
        sent: list[tuple[str, str]] = []
        monkeypatch.setattr(
            workbench_queue,
            "_sender_override",
            lambda s, prompt, _cwd: sent.append((s, prompt)) or True,
        )
        try:
            workbench_queue.enqueue(
                sid, text="进度？", prompt="进度？", auto_schedule=False
            )
            res = workbench_queue.try_auto_inject(
                sid, records=tool_only_records, sync=True
            )
            assert res["injected"] is True
            assert sent == [(sid, "进度？")]
            assert workbench_queue.list_queue(sid) == []
        finally:
            workbench_queue.reset_runtime_state()

    def test_external_live_cli_process_without_tmux_stays_busy(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """非托管外部终端（无 tmux 但本机仍有活跃 CLI 进程）时，不得误判为空闲。"""
        from types import SimpleNamespace

        from frago.server.services import tmux_sessions_service as tsvc
        from frago.server.services import ui_session_runner as usr
        from frago.session import agy_store

        sid = "external-live-agy-session"
        monkeypatch.setattr(record_reader, "detect_family", lambda _sid: "agy")
        monkeypatch.setattr(
            usr,
            "get_runner",
            lambda: SimpleNamespace(_pool=SimpleNamespace(peek=lambda _sid: None)),
        )
        monkeypatch.setattr(tsvc, "find_for_session", lambda _sid: None)
        monkeypatch.setattr(workbench_queue, "_is_session_physically_dead", lambda _sid: False)
        monkeypatch.setattr(
            workbench_queue, "_get_ontology_error_settled_ts", lambda _sid, **_kw: None
        )
        monkeypatch.setattr(
            agy_store,
            "latest_turn",
            lambda _sid: SimpleNamespace(
                turn_id="0",
                done=False,
                pending_bg_tasks=True,
                turn_outcome="running",
            ),
        )

        assert workbench_queue.is_session_busy(sid) is True


class TestColdStartExemptionEndToEnd:
    """PM-RELEASE-20261217-AGY-QUEUE-STUCK-1 改造 1：
    全链路不打桩 _sender_override，验证 try_auto_inject -> send_when_idle -> submit_when_idle ->
    WarmSessionPool.acquire（池空冷启动 & 池内死句柄重拉）-> reconcile_pooled_session_idle ->
    submit + landed 完整走通，且首拍消费后二次调用不误豁免、adopted 与转录增长均撤销豁免。"""

    @staticmethod
    def _write_agy_stale_bg_transcript(app_dir: Path, sid: str) -> Path:
        tdir = app_dir / "brain" / sid / ".system_generated" / "logs"
        tdir.mkdir(parents=True, exist_ok=True)
        tpath = tdir / "transcript.jsonl"
        rows = [
            {
                "step_index": 0,
                "type": "USER_INPUT",
                "content": "<USER_REQUEST>check uat</USER_REQUEST>",
            },
            {
                "step_index": 1,
                "source": "MODEL",
                "type": "GENERIC",
                "status": "RUNNING",
                "content": f"Tool is running as a background task with task id: {sid}/task-2198\n",
            },
            {
                "step_index": 2,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "content": "请在浏览器完成 SSO 登录后回复好了。",
            },
        ]
        tpath.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")
        return tpath

    @pytest.mark.parametrize("with_dead_pool_handle", [False, True])
    def test_try_auto_inject_real_chain_cold_start_exempts_stale_bg_and_consumes_once(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        with_dead_pool_handle: bool,
    ) -> None:
        import dataclasses
        import subprocess
        from types import SimpleNamespace

        from frago.agent_driver.driver import load_driver as real_load_driver
        from frago.agent_driver.pool import WarmSessionPool
        from frago.agent_driver.tmux_session import TmuxAgentSession
        from frago.server.services import session_send
        from frago.server.services import tmux_sessions_service as tsvc
        from frago.server.services import ui_session_runner as usr
        from frago.session import agy_store

        sid = "f6aa73ac-9242-4afa-8889-3fb0608ceddf"
        app_dir = tmp_path / "antigravity-cli"
        monkeypatch.setenv("FRAGO_AGY_APP_DIR", str(app_dir))
        agy_store.clear_poll_caches()
        tpath = self._write_agy_stale_bg_transcript(app_dir, sid)

        qdir = tmp_path / "q"
        qdir.mkdir(parents=True)
        monkeypatch.setattr(workbench_queue, "queue_dir", lambda _sid: qdir)
        monkeypatch.setattr(workbench_queue, "_sender_override", None)
        monkeypatch.setattr(record_reader, "detect_family", lambda _sid: "agy")
        monkeypatch.setattr(tsvc, "find_for_session", lambda _sid: None)
        monkeypatch.setattr(workbench_queue, "_is_session_physically_dead", lambda _sid: True)
        monkeypatch.setattr(
            workbench_queue, "_get_ontology_error_settled_ts", lambda _sid, **_kw: None
        )
        monkeypatch.setattr(session_send, "_mark_ontology_turn_started", lambda *_a, **_kw: None)
        monkeypatch.setattr(
            session_send,
            "resolve_target",
            lambda _sid, **_kw: session_send.SendTarget(
                session_id=sid,
                family="agy",
                agent_type="agy",
                cwd=str(tmp_path),
                is_new=False,
            ),
        )

        # 用 fake tmux runner 支撑真实的 WarmSessionPool.acquire -> TmuxAgentSession.open()
        tmux_alive = {"flag": False}
        ready_pane = (
            " Verbosity is now medium by default.\n\n>\n\n"
            "? for shortcuts                                                                 Gemini 3.8 Flash · medium\n"
        )
        submitted: list[str] = []

        def fake_tmux_runner(argv: list[str]) -> str:
            sub = argv[1] if len(argv) > 1 else ""
            if sub == "has-session":
                if tmux_alive["flag"]:
                    return ""
                raise subprocess.CalledProcessError(1, argv)
            if sub == "new-session":
                tmux_alive["flag"] = True
                return ""
            if sub == "kill-session":
                tmux_alive["flag"] = False
                return ""
            if sub == "capture-pane":
                return ready_pane
            if sub == "display-message":
                return "agy"
            return ""

        records_state = [
            SimpleNamespace(
                id="ag2:say",
                kind="agent.say",
                payload={"text": "请在浏览器完成 SSO 登录后回复好了。"},
            )
        ]
        monkeypatch.setattr(
            record_reader,
            "read_records",
            lambda _sid, **_kw: list(records_state),
        )

        def fake_submit(sess: TmuxAgentSession, text: str) -> None:
            submitted.append(text)
            records_state.append(
                SimpleNamespace(
                    id=f"ag{len(records_state) + 2}:user",
                    kind="user.say",
                    payload={"text": text},
                )
            )

        fake_driver = dataclasses.replace(
            real_load_driver("agy"),
            submit=fake_submit,
            clear_input=None,
            exception_handlers=[],
        )

        from frago.agent_driver import pool as pool_mod

        monkeypatch.setattr(pool_mod, "load_driver", lambda _t: fake_driver)

        pool = WarmSessionPool(
            max_size=4,
            runner=fake_tmux_runner,
            reconcile_idle=usr.reconcile_pooled_session_idle,
        )
        if with_dead_pool_handle:
            # 模拟池中残留一个已死亡的旧句柄：acquire() 必须丢弃并重新 open()，同样获得冷启动首拍豁免
            dead_old = TmuxAgentSession(
                session_id=sid,
                driver=fake_driver,
                cwd=str(tmp_path),
                native_session_id=True,
                runner=fake_tmux_runner,
            )
            dead_old.status = "dead"
            pool._sessions[sid] = dead_old

        runner = usr.UiSessionRunner(pool=pool, cwd=str(tmp_path), agent_type="agy")
        monkeypatch.setattr(usr, "get_runner", lambda: runner)
        workbench_queue.reset_runtime_state()

        try:
            workbench_queue.enqueue(
                sid, text="好了", prompt="好了", auto_schedule=False
            )
            res = workbench_queue.try_auto_inject(
                sid, records=list(records_state), sync=True
            )
            assert res["injected"] is True
            assert res["delivered"] is True
            assert submitted == ["好了"]
            assert workbench_queue.list_queue(sid) == []

            # 首拍消费后标记已清零：同一承载在转录仍停留在旧 pending_bg_tasks 时，二次 submit_when_idle 不得再豁免
            live_session = pool.peek(sid)
            assert live_session is not None
            assert live_session.is_cold_start_pending_first_turn() is False
            second = runner.submit_when_idle(
                sid,
                "第二条不应越过未完成回合",
                landed=lambda: True,
                agent_type="agy",
                cwd=str(tmp_path),
                confirm_s=0.1,
                poll_s=0.01,
            )
            assert second == "not_now"
            assert submitted == ["好了"]

            # 验证冷启动后若转录文件大小相对基线增长（外部/并发写入），豁免标记自动撤销
            live_session._mark_fresh_cold_start()
            assert live_session.is_cold_start_pending_first_turn() is True
            with tpath.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"step_index": 3, "type": "GENERIC", "status": "DONE"}) + "\n")
            assert live_session.is_cold_start_pending_first_turn() is False

            # 验证 adopted 孤儿接管会话绝不带有冷启动豁免
            live_session._mark_fresh_cold_start()
            WarmSessionPool._adopt(live_session)
            assert live_session.adopted is True
            assert live_session.is_cold_start_pending_first_turn() is False
        finally:
            workbench_queue.reset_runtime_state()
            agy_store.clear_poll_caches()







