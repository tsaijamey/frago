"""纯卡片解析单测。"""

from __future__ import annotations

import json

from frago.decision_inbox.card_parser import (
    card_in,
    extract_decision_card_detail,
    render_decision_card_fallback_text,
    split_text_and_decision_card,
)


def test_card_in_parses_fence_and_ui_component_json() -> None:
    fence_text = """准备好了，请拍板：
```answer-needed-by-human
type: single-choice
question: 是否清理 30 天未访问缓存？
why: 已占用 1.2GB
options:
  - key: A
    label: 仅清理 tmp
    effect: 释放 800MB
    recommended: true
  - key: B
    label: 保留不动
    effect: 不改磁盘
```
"""
    card = card_in(fence_text)
    assert card is not None
    assert card["question"] == "是否清理 30 天未访问缓存？"
    assert card["options"] == ["仅清理 tmp", "保留不动"]
    assert card["recommended"] == "仅清理 tmp"

    detail = extract_decision_card_detail(fence_text)
    assert detail is not None
    assert detail["action_type"] == "single-choice"
    assert detail["why"] == "已占用 1.2GB"
    assert detail["recommended"] == "A"
    assert detail["options"][0]["effect"] == "释放 800MB"

    ui_payload = {
        "frago_ui_component": "decision-card",
        "data": {
            "type": "binary",
            "question": "是否发送日报？",
            "why": "外部群发不可撤回",
            "options": [
                {"key": "approve", "label": "确认发送", "effect": "推送飞书", "recommended": True},
                {"key": "reject", "label": "暂不发送", "effect": "保持草稿"},
            ],
        },
    }
    ui_text = "请看：\n" + json.dumps(ui_payload, ensure_ascii=False)
    ui_card = card_in(ui_text)
    assert ui_card is not None
    assert ui_card["question"] == "是否发送日报？"
    assert ui_card["recommended"] == "确认发送"

    ui_detail = extract_decision_card_detail(ui_text)
    assert ui_detail is not None
    assert ui_detail["action_type"] == "binary"
    assert ui_detail["recommended"] == "approve"


def test_card_parser_preserves_allowed_operators_and_renders_fallback_text() -> None:
    # 1. JSON 组件保留 allowed_operators 与 allowed_operator_labels
    ui_payload = {
        "frago_ui_component": "decision-card",
        "data": {
            "type": "single-choice",
            "question": "是否合入生产分支？",
            "options": [{"key": "A", "label": "合入", "effect": "合并至 main"}],
            "allowed_operators": ["ou_wt", "ou_zs"],
            "allowed_operator_labels": ["汪婷", "张三"],
        },
    }
    clean_text, json_detail = split_text_and_decision_card(
        "请确认：\n" + json.dumps(ui_payload, ensure_ascii=False)
    )
    assert clean_text == "请确认："
    assert json_detail is not None
    assert json_detail["allowed_operators"] == ["ou_wt", "ou_zs"]
    assert json_detail["allowed_operator_labels"] == ["汪婷", "张三"]

    fallback_with_labels = render_decision_card_fallback_text(json_detail)
    assert "指定决策人：汪婷、张三" in fallback_with_labels

    # 2. YAML 围栏同时兼容显式字段与 ID|显示名 简写
    yaml_text = """```answer-needed-by-human
type: single-choice
question: 是否执行数据库迁移？
allowed_operators:
  - ou_wt|汪婷
  - "@SENDER"
options:
  - key: A
    label: 执行
    effect: 立即迁移
```"""
    yaml_detail = extract_decision_card_detail(yaml_text)
    assert yaml_detail is not None
    assert yaml_detail["allowed_operators"] == ["ou_wt", "@sender"]
    assert yaml_detail["allowed_operator_labels"] == ["汪婷", "@sender"]

    # 3. 仅有 allowed_operators 时降级文本回落显示 ID；无指定人时不渲染该行
    fallback_ids_only = render_decision_card_fallback_text(
        {
            "type": "single-choice",
            "question": "确认删除？",
            "options": [{"key": "A", "label": "删除", "effect": "永久清理"}],
            "allowed_operators": ["ou_only_1", "ou_only_2"],
        }
    )
    assert "指定决策人：ou_only_1、ou_only_2" in fallback_ids_only

    fallback_open = render_decision_card_fallback_text(
        {
            "type": "single-choice",
            "question": "谁都可以确认？",
            "options": [{"key": "A", "label": "确认", "effect": "继续"}],
        }
    )
    assert "指定决策人：" not in fallback_open


def test_card_parser_require_all_and_countersign_fallback_text() -> None:
    # 1. JSON 组件透传 require_all=True，降级纯文本渲染会签模式说明
    ui_payload = {
        "frago_ui_component": "decision-card",
        "data": {
            "type": "single-choice",
            "question": "是否启动三方会签发布？",
            "options": [{"key": "A", "label": "同意", "effect": "执行发布"}],
            "allowed_operators": ["ou_wt", "ou_jhw"],
            "allowed_operator_labels": ["汪婷", "纪宏伟"],
            "require_all": True,
        },
    }
    clean_text, json_detail = split_text_and_decision_card(
        "请各位确认：\n" + json.dumps(ui_payload, ensure_ascii=False)
    )
    assert clean_text == "请各位确认："
    assert json_detail is not None
    assert json_detail["require_all"] is True
    fallback_cs = render_decision_card_fallback_text(json_detail)
    assert "会签模式：需全员逐人确认（汪婷、纪宏伟）" in fallback_cs
    assert "指定决策人：" not in fallback_cs

    # 2. YAML 围栏透传 require_all=True，仅有 ID 时回落显示 ID
    yaml_text = """```answer-needed-by-human
type: single-choice
question: 是否执行迁移？
require_all: true
allowed_operators:
  - ou_a
  - ou_b
options:
  - key: A
    label: 同意
    effect: 执行迁移
```"""
    yaml_detail = extract_decision_card_detail(yaml_text)
    assert yaml_detail is not None
    assert yaml_detail["require_all"] is True
    fallback_ids = render_decision_card_fallback_text(yaml_detail)
    assert "会签模式：需全员逐人确认（ou_a、ou_b）" in fallback_ids

    # 3. 未传 require_all 时默认为 False，保持普通指定人降级文本
    plain_detail = extract_decision_card_detail(
        json.dumps(
            {
                "frago_ui_component": "decision-card",
                "data": {
                    "type": "single-choice",
                    "question": "普通审批",
                    "options": [{"key": "A", "label": "好", "effect": "执行"}],
                    "allowed_operators": ["ou_wt"],
                    "allowed_operator_labels": ["汪婷"],
                },
            },
            ensure_ascii=False,
        )
    )
    assert plain_detail is not None
    assert plain_detail["require_all"] is False
    assert "指定决策人：汪婷" in render_decision_card_fallback_text(plain_detail)
    assert "会签模式：" not in render_decision_card_fallback_text(plain_detail)
