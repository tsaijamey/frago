"""Contract tests: PA_SYSTEM_PROMPT 与飞书渠道指引必须由本体策略真源动态生成且清零旧纯文本口径。"""

import frago.server.services.pa_prompts as M
from frago.server.services.channel_policy import get_channel_policy
from frago.server.services.pa_prompts import (
    PA_QUEUE_FEISHU_REPLY_GUIDE,
    PA_SYSTEM_PROMPT,
    build_pa_queue_feishu_reply_guide,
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
    """已移除旧版 schedule 失败模板。"""
    assert not hasattr(M, "PA_SCHEDULE_FAILED_TEMPLATE")


def test_no_redundant_preset_roleplay_bloat() -> None:
    """已去掉冗余角色台词与旧版指令教学，避免与完善的系统背景信息重复。"""
    assert "LORD" not in PA_SYSTEM_PROMPT
    assert "frago agent start" not in PA_SYSTEM_PROMPT
    assert "常驻主控会话" not in PA_SYSTEM_PROMPT


def test_channel_delivery_prompt_aligned_with_ontology_and_cleans_obsolete_copy() -> None:
    """飞书提示词必须由 frago.json 策略动态生成，彻底清零旧版纯文本与禁交互卡表述。"""
    cap = get_channel_policy("feishu").capability

    assert "frago agent attach" in PA_SYSTEM_PROMPT
    assert "file://" in PA_SYSTEM_PROMPT
    assert "只能发送纯文本" not in PA_SYSTEM_PROMPT
    assert "无法渲染交互卡" not in PA_SYSTEM_PROMPT

    feishu_prompt = build_pa_system_prompt("feishu")
    assert "消息来源是飞书" in feishu_prompt
    assert "Card 2.0" in feishu_prompt
    assert str(cap.short_text_max_chars) in feishu_prompt
    assert str(cap.comfortable_read_chars) in feishu_prompt
    assert str(cap.overflow_summary_max_chars) in feishu_prompt
    assert "frago agent attach" in feishu_prompt
    assert "只能发送纯文本" not in feishu_prompt
    assert "无法渲染交互卡" not in feishu_prompt

    # 多机器人名称（feishu:cli_xxx）同样归一化至 feishu 策略
    assert build_pa_system_prompt("feishu:cli_aa86cd97a4b81ccb") == feishu_prompt

    # 队列批级飞书须知同样清零过时表述并支持可选固定群云文档注入
    assert "Card 2.0" in PA_QUEUE_FEISHU_REPLY_GUIDE
    assert "feishu_group_doc" in PA_QUEUE_FEISHU_REPLY_GUIDE
    assert "PDF" in PA_QUEUE_FEISHU_REPLY_GUIDE
    assert "只能发送纯文本" not in PA_QUEUE_FEISHU_REPLY_GUIDE
    assert "无法渲染交互卡" not in PA_QUEUE_FEISHU_REPLY_GUIDE
    assert "暂未内置直建飞书云文档" not in PA_QUEUE_FEISHU_REPLY_GUIDE

    with_doc = build_pa_queue_feishu_reply_guide(
        pinned_doc_url="https://example.feishu.cn/docx/doxcnTest",
        pinned_doc_title="大助理 · 工作档案",
    )
    assert "[本群固定承载文档]" in with_doc
    assert "https://example.feishu.cn/docx/doxcnTest" in with_doc
