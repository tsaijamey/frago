"""Read-only CLI and controlled refresh entrypoints for `frago model-ranking`."""

from __future__ import annotations

import json
import sys

import click

from frago.cli.agent_friendly import AgentFriendlyCommand, AgentFriendlyGroup
from frago.ontology.runtime import is_kernel_disabled
from frago.ranking import (
    RefreshAlreadyRunningError,
    build_routing_overview,
    clear_quota_signals,
    filter_ranking_items,
    get_snapshot_status_summary,
    is_snapshot_stale,
    load_latest_snapshot,
    recommend_for_tier,
    refresh_model_ranking,
)


@click.group(name="model-ranking", cls=AgentFriendlyGroup)
def model_ranking_group() -> None:
    """查看本机 Harness 官方订阅实况、每日模型能力效能比排名与分身推荐。"""


@model_ranking_group.command(name="list", cls=AgentFriendlyCommand)
@click.option(
    "--scene",
    type=click.Choice(["efficiency", "fast", "reasoning", "long_context"], case_sensitive=False),
    default="efficiency",
    show_default=True,
    help="排序场景：efficiency(综合效能比) | fast(极速速查) | reasoning(复杂攻坚) | long_context(长上下文)",
)
@click.option(
    "--harness",
    default=None,
    help="按兼容 Harness 过滤（agy | codex | opencode | coreagent）",
)
@click.option(
    "--source",
    type=click.Choice(["all", "official", "profile"], case_sensitive=False),
    default="all",
    show_default=True,
    help="来源筛选：all | official | profile",
)
@click.option("--vision", "vision_only", is_flag=True, help="仅显示支持读图（多模态）的模型")
@click.option("--top", type=int, default=20, show_default=True, help="最多显示条数")
@click.option("--json", "as_json", is_flag=True, help="以 JSON 格式输出")
def cmd_list(
    scene: str,
    harness: str | None,
    source: str,
    vision_only: bool,
    top: int,
    as_json: bool,
) -> None:
    """只读查看当日模型能力与效能比排名（直接读取 latest.json，<30ms）。"""
    if harness and is_kernel_disabled(harness):
        click.echo(f"Error: {harness} 当前已临时禁用。", err=True)
        sys.exit(2)
    snap = load_latest_snapshot()
    items = filter_ranking_items(
        snap,
        scene=scene,
        harness=harness,
        source=source,
        vision_only=vision_only,
        top=top,
    )
    if as_json:
        payload = {
            "has_snapshot": snap is not None,
            "snapshot_date": snap.get("snapshot_date") if snap else None,
            "generated_at": snap.get("generated_at") if snap else None,
            "stale": is_snapshot_stale(snap),
            "scene": scene,
            "items": items,
            "unavailable_items": (snap or {}).get("unavailable_items") or [],
            "recommendations": (snap or {}).get("recommendations") or {},
        }
        click.echo(json.dumps(payload, ensure_ascii=False, indent=2))
        return

    if not snap:
        click.echo("尚未生成模型排名快照。请先执行 `frago model-ranking refresh`。")
        return

    click.echo(
        f"每日模型排名（快照：{snap.get('snapshot_date')} / 场景：{scene} / 共 {len(items)} 条）"
    )
    if not items:
        click.echo("  （当前筛选条件下无可用模型）")
        return
    for idx, it in enumerate(items, start=1):
        src = it.get("source_label") or it.get("source_kind")
        cap = it.get("capability_score")
        spd = it.get("speed_score")
        eff = it.get("efficiency_score")
        ttft = it.get("ttft_ms")
        tps = it.get("tps")
        vision_tag = " [读图]" if it.get("supports_vision") else ""
        quota_tag = (
            f" [余量{it['quota_remaining_pct']}%]"
            if it.get("quota_remaining_pct") is not None
            else ""
        )
        click.echo(
            f"  #{idx:<2d} {it.get('model_id')} ({src}){vision_tag}{quota_tag} | "
            f"能力:{cap} 速度:{spd} (TTFT {ttft}ms, {tps} tok/s) 效能比:{eff} | "
            f"档位:{','.join(it.get('recommended_tiers') or [])} | 兼容:{','.join(it.get('compatible_harnesses') or [])}"
        )


@model_ranking_group.command(name="recommend", cls=AgentFriendlyCommand)
@click.option(
    "--tier",
    type=click.Choice(["T1", "T2", "T3", "T4"], case_sensitive=False),
    default="T2",
    show_default=True,
    help="任务档位：T1(极速速查) | T2(常规并行) | T3(复杂攻坚) | T4(长上下文)",
)
@click.option("--harness", default=None, help="限定目标 Harness")
@click.option("--vision", "vision_only", is_flag=True, help="任务含读图需求时过滤纯文本模型")
@click.option("--top", type=int, default=3, show_default=True, help="返回推荐条数")
@click.option("--json", "as_json", is_flag=True, help="以 JSON 格式输出")
def cmd_recommend(
    tier: str,
    harness: str | None,
    vision_only: bool,
    top: int,
    as_json: bool,
) -> None:
    """按任务档位（T1–T4）推荐 Top-N 最优分身调度组合。"""
    if harness and is_kernel_disabled(harness):
        click.echo(f"Error: {harness} 当前已临时禁用。", err=True)
        sys.exit(2)
    snap = load_latest_snapshot()
    overview = build_routing_overview(snap)
    picks = recommend_for_tier(
        snap,
        tier=tier,
        harness=harness,
        vision_only=vision_only,
        top=top,
        routing_overview=overview,
    )
    if as_json:
        click.echo(
            json.dumps(
                {
                    "tier": tier.upper(),
                    "vision_only": vision_only,
                    "has_snapshot": snap is not None,
                    "main_harness": overview["main_harness"],
                    "routing_mode": overview["routing_mode"],
                    "routing_reason_code": overview["routing_reason_code"],
                    "routing_reason": overview["routing_reason"],
                    "quota_signals": overview["quota_signals"],
                    "recommendations": picks,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return

    click.echo(
        f"当前路由模式：{overview['routing_mode']}（主底座：{overview['main_harness']}）"
        f" — {overview['routing_reason']}"
    )
    if overview["quota_signals"]:
        click.echo(f"活跃运行期冷却信号：{len(overview['quota_signals'])} 条（可用 `frago model-ranking clear-cooldown` 清除）")
    if not picks:
        click.echo(f"当前无满足 {tier.upper()} 条件的可用模型。")
        return
    click.echo(f"任务档位 {tier.upper()} 推荐 Top-{len(picks)}：")
    for idx, it in enumerate(picks, start=1):
        click.echo(
            f"  {idx}. {it.get('primary_harness')} + {it.get('profile_id')} / {it.get('model_id')} "
            f"(效能比 {it.get('efficiency_score')} | 能力 {it.get('capability_score')} | 速度 {it.get('speed_score')})"
        )
        click.echo(f"     {it.get('clone_cli_example')}")


@model_ranking_group.command(name="subscriptions", cls=AgentFriendlyCommand)
@click.option("--json", "as_json", is_flag=True, help="以 JSON 格式输出")
def cmd_subscriptions(as_json: bool) -> None:
    """只读查看活跃 Harness 官方订阅探测实况。"""
    snap = load_latest_snapshot()
    subs = [
        s
        for s in ((snap or {}).get("harness_subscriptions") or [])
        if isinstance(s, dict) and not is_kernel_disabled(str(s.get("agent_type") or ""))
    ]
    if as_json:
        click.echo(
            json.dumps(
                {
                    "snapshot_at": snap.get("snapshot_at") if snap else None,
                    "never_probed": snap is None,
                    "probe_rev": int((snap or {}).get("probe_rev") or 0),
                    "harnesses": subs,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return

    if not subs:
        click.echo("尚未执行订阅探测。请执行 `frago model-ranking refresh --no-endpoint-probe`。")
        return
    click.echo(f"本机 Harness 官方订阅实况（快照：{snap.get('snapshot_at') if snap else '-'}）：")
    for s in subs:
        flag = "已订阅" if s.get("has_official_subscription") else "无官方订阅"
        click.echo(
            f"  - {s.get('agent_type'):<10s} [{s.get('subscription_status')}] {flag} | "
            f"当前绑定: {s.get('binding_mode')} ({s.get('bound_profile_name')}) | "
            f"官方模型数: {s.get('official_models_count', 0)}"
        )


@model_ranking_group.command(name="status", cls=AgentFriendlyCommand)
@click.option("--json", "as_json", is_flag=True, help="以 JSON 格式输出")
def cmd_status(as_json: bool) -> None:
    """只读查看最近一次排名刷新状态、当前路由模式、冷却信号与下次定时排程时间。"""
    info = get_snapshot_status_summary()
    overview = build_routing_overview()
    info["main_harness"] = overview["main_harness"]
    info["disabled_harnesses"] = overview["disabled_harnesses"]
    info["routing_mode"] = overview["routing_mode"]
    info["routing_reason_code"] = overview["routing_reason_code"]
    info["routing_reason"] = overview["routing_reason"]
    info["quota_signals"] = overview["quota_signals"]
    if as_json:
        click.echo(json.dumps(info, ensure_ascii=False, indent=2))
        return
    click.echo(
        f"快照状态: {'已就绪' if info['has_snapshot'] else '未生成'} | "
        f"日期: {info.get('snapshot_date') or '-'} | "
        f"过期: {info.get('stale')} | "
        f"下次排程: {info.get('next_scheduled_at')}"
    )
    click.echo(
        f"路由状态: {overview['routing_mode']} (主底座: {overview['main_harness']}) | "
        f"活跃冷却信号: {len(overview['quota_signals'])} 条"
    )
    click.echo(f"判定说明: {overview['routing_reason']}")


_CLEAR_QUOTA_CONTRACT = None


def _get_clear_quota_contract():
    global _CLEAR_QUOTA_CONTRACT
    if _CLEAR_QUOTA_CONTRACT is None:
        from frago.ontology.runtime import build_clear_runtime_quota_signals_contract

        _CLEAR_QUOTA_CONTRACT = build_clear_runtime_quota_signals_contract()
    return _CLEAR_QUOTA_CONTRACT


@model_ranking_group.command(name="clear-cooldown", cls=AgentFriendlyCommand)
@click.option("--harness", default=None, help="仅清除指定活跃底座的冷却信号（agy | codex | opencode | coreagent）")
@click.option("--group", "model_group", default=None, help="配合 --harness 仅清除指定模型组冷却")
@click.option("--signal-id", "signal_id", default=None, help="精确清除指定 signal_id")
@click.option("--json", "as_json", is_flag=True, help="以 JSON 格式输出")
def cmd_clear_cooldown(
    harness: str | None,
    model_group: str | None,
    signal_id: str | None,
    as_json: bool,
) -> None:
    """一键清除运行期 429/配额耗尽冷却信号（与 WebUI 同源 Gate 3 契约）。"""
    from frago.ontology.contracts import ActionContractError, ontological_action

    contract = _get_clear_quota_contract()

    @ontological_action(contract)
    def _exec(*, harness: str | None, model_group: str | None, signal_id: str | None) -> dict:
        cleared, remaining = clear_quota_signals(
            signal_id=signal_id,
            harness=harness,
            model_group=model_group,
        )
        overview = build_routing_overview(quota_signals=remaining)
        return {
            "ok": True,
            "cleared_count": cleared,
            "main_harness": overview["main_harness"],
            "routing_mode": overview["routing_mode"],
            "routing_reason_code": overview["routing_reason_code"],
            "routing_reason": overview["routing_reason"],
            "quota_signals": overview["quota_signals"],
        }

    try:
        res = _exec(harness=harness, model_group=model_group, signal_id=signal_id)
    except ActionContractError as exc:
        click.echo(f"Error: {exc}", err=True)
        sys.exit(2)

    if as_json:
        click.echo(json.dumps(res, ensure_ascii=False, indent=2))
        return
    click.echo(
        f"[OK] 已清除 {res['cleared_count']} 条冷却信号；"
        f"当前路由模式：{res['routing_mode']} — {res['routing_reason']}"
    )


@model_ranking_group.command(name="refresh", cls=AgentFriendlyCommand)
@click.option(
    "--no-endpoint-probe",
    is_flag=True,
    help="仅刷新订阅状态与基准分，跳过 API 端点流式测速（零 API 消耗）",
)
@click.option(
    "--scheduled",
    is_flag=True,
    help="标记本次刷新由每日系统定时排程触发",
)
@click.option("--json", "as_json", is_flag=True, help="以 JSON 格式输出")
def cmd_refresh(
    no_endpoint_probe: bool,
    scheduled: bool,
    as_json: bool,
) -> None:
    """触发一次全量官方订阅探测 + 端点测速 + 每日模型效能比快照刷新。"""
    trigger = "schedule" if scheduled else "manual_cli"
    try:
        snapshot = refresh_model_ranking(
            trigger_source=trigger,
            include_endpoint_probe=not no_endpoint_probe,
        )
    except RefreshAlreadyRunningError as exc:
        if as_json:
            click.echo(
                json.dumps(
                    {"status": "already_running", "error": str(exc)},
                    ensure_ascii=False,
                )
            )
        else:
            click.echo(f"提示：{exc}", err=True)
        sys.exit(2)
    except Exception as exc:
        if as_json:
            click.echo(
                json.dumps({"status": "failed", "error": str(exc)}, ensure_ascii=False)
            )
        else:
            click.echo(f"Error: {exc}", err=True)
        sys.exit(1)

    if as_json:
        click.echo(json.dumps(snapshot, ensure_ascii=False, indent=2))
        return
    summary = snapshot.get("summary") or {}
    click.echo(
        f"[{snapshot.get('status')}] 已更新每日模型排名快照 ({snapshot.get('snapshot_date')})："
        f"可用候选 {summary.get('total_candidates', 0)} 条，"
        f"已订阅 Harness: {', '.join(summary.get('subscribed_harnesses') or []) or '无'}。"
    )
