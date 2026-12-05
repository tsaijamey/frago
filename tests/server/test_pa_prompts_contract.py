"""Contract tests: PA_SYSTEM_PROMPT 必须保持极简渠道投递约束，不再塞入冗余预设台词。"""

import frago.server.services.pa_prompts as M
from frago.server.services.pa_prompts import (
    PA_SYSTEM_PROMPT,
    build_pa_system_prompt,
)


def test_no_json_decision_protocol() -> None:
    """提示词不得再教"最终输出 JSON 数组"决策协议。"""
    assert "JSON 数组" not in PA_SYSTEM_PROMPT
    assert "JSON.parse" not in PA_SYSTEM_PROMPT
    assert '"action"' not in PA_SYSTEM_PROMPT
    assert "空闲时输出: `[]`" not in PA_SYSTEM_PROMPT


def test_correction_template_removed() -> None:
    """JSON 纠错模板属死代码，已删。"""
    assert not hasattr(M, "PA_OUTPUT_FORMAT_CORRECTION_TEMPLATE")


def test_schedule_failed_template_removed() -> None:
    assert not hasattr(M, "PA_SCHEDULE_FAILED_TEMPLATE")


def test_no_redundant_preset_roleplay_bloat() -> None:
    """已去掉冗余角色台词与旧版指令教学，避免与完善的系统背景信息重复。"""
    assert "LORD" not in PA_SYSTEM_PROMPT
    assert "frago agent start" not in PA_SYSTEM_PROMPT
    assert "常驻主控会话" not in PA_SYSTEM_PROMPT


def test_channel_delivery_and_no_interactive_card_constraint() -> None:
    """极简提示词必须声明消息来源/返回渠道、禁止交互卡、仅纯文本与文档/文件。"""
    assert "交互卡" in PA_SYSTEM_PROMPT
    assert "plain text" in PA_SYSTEM_PROMPT
    assert "文档、文件" in PA_SYSTEM_PROMPT

    feishu_prompt = build_pa_system_prompt("feishu")
    assert "消息来源是飞书" in feishu_prompt
    assert "发回飞书" in feishu_prompt
    assert "交互卡" in feishu_prompt
    assert "plain text" in feishu_prompt
    assert "文档、文件" in feishu_prompt
