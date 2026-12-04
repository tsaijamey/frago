#!/usr/bin/env python3
"""``frago usage`` —— 用量账本的日报、覆盖情况与回填。

在这条命令之前，"这个月谁花了多少"只能手搓脚本：账只活在会话转录里（会被内核压缩覆写），
命令行没有任何入口。**没有命令行入口的统计等于不存在。**

三个子命令：

- ``report``：按日 / 来源 / 员工 / 服务商出表，默认今天。``--json`` 给机器读。
- ``sources``：每个源覆盖到什么程度，含"已知被压缩的会话数"（缺失量不可知，不写 0）。
- ``backfill``：把三个源的转录增量灌进 ``~/.frago/usage/ingest.jsonl``；``--dry-run`` 只算不写。

口径全部来自 :mod:`frago.session.usage_tick` 与 :mod:`frago.session.usage_ledger`，本模块只
负责摆盘。四字段固定顺序：input / output / cache_creation / cache_read。
"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any

import click

from frago.session.usage_ledger import (
    AGGREGATE_KEYS,
    aggregate,
    dedup,
    disabled,
    iter_rows,
)
from frago.session.usage_tick import USAGE_FIELDS

from .agent_friendly import AgentFriendlyCommand, AgentFriendlyGroup, BusinessError

#: 走 Rust 侧 frago-core 的那一路（chat / ask / observer / 判读）。本次授权不含 Rust，
#: 所以这一路在日报里必须**写明没有数据**，不许空着、也不许假装是 0。
MIMO_ROLES = frozenset({"lightagent", "observer", "review", "ask", "search", "title", "chat"})
MIMO_NOTE = "本阶段无数据（需 Rust 侧）"

_FIELD_HEADERS = ["input", "output", "cache_create", "cache_read"]

_VIEW_LABELS = {
    "day": "按日",
    "source": "按来源",
    "employee": "按归属员工",
    "provider": "按服务商",
    "kernel": "按内核",
    "role": "按角色",
}


@click.group("usage", cls=AgentFriendlyGroup)
def usage_group():
    """Token 用量账本：日报、覆盖情况、回填。

    \b
    frago usage report --day 2026-12-02 --by source
    frago usage report --month 2026-12 --by day
    frago usage sources
    frago usage backfill --dry-run
    """
    pass


def _scope(day: str | None, month: str | None) -> tuple[str | None, str | None]:
    """把 ``--day`` / ``--month`` 收敛成一个过滤口径。都不给就是今天。"""
    if day and month:
        raise BusinessError(
            "--day 与 --month 只能给一个",
            "frago usage report --day 2026-12-02 --by source",
            "frago usage report --month 2026-12 --by day",
        )
    if day:
        try:
            datetime.strptime(day, "%Y-%m-%d")
        except ValueError:
            raise BusinessError(
                f"--day 要 YYYY-MM-DD，收到 '{day}'",
                "frago usage report --day 2026-12-02 --by source",
            ) from None
        return day, None
    if month:
        try:
            datetime.strptime(month, "%Y-%m")
        except ValueError:
            raise BusinessError(
                f"--month 要 YYYY-MM，收到 '{month}'",
                "frago usage report --month 2026-12 --by day",
            ) from None
        return None, month
    return datetime.now().astimezone().strftime("%Y-%m-%d"), None


def _row_in_scope(row: dict[str, Any], day: str | None, month: str | None) -> bool:
    row_day = row.get("day")
    if not isinstance(row_day, str):
        return False
    if day is not None:
        return row_day == day
    if month is not None:
        return row_day.startswith(month)
    return True


def _is_mimo(row: dict[str, Any]) -> bool:
    """这一行是不是走 Rust 侧的那一路（本次授权不含 R1–R5）。"""
    if row.get("origin") == "kernel":
        return True
    role = row.get("role")
    return isinstance(role, str) and role in MIMO_ROLES


def _fmt_tokens(bucket: dict[str, Any]) -> dict[str, int]:
    tokens = bucket.get("tokens")
    tokens = tokens if isinstance(tokens, dict) else {}
    return {field: int(tokens.get(field, 0) or 0) for field in USAGE_FIELDS}


def _print_table(headers: list[str], rows: list[list[str]]) -> None:
    """等宽表：表头加下划线分隔。列宽按内容算，中文按两格算。"""

    def width(text: str) -> int:
        return sum(2 if ord(ch) > 0x2E80 else 1 for ch in text)

    widths = [width(h) for h in headers]
    for row in rows:
        for idx, cell in enumerate(row):
            widths[idx] = max(widths[idx], width(cell))

    def pad(text: str, target: int, left: bool = False) -> str:
        fill = " " * (target - width(text))
        return fill + text if left else text + fill

    click.echo("  ".join(pad(h, widths[idx]) for idx, h in enumerate(headers)))
    click.echo("  ".join("-" * widths[idx] for idx in range(len(headers))))
    for row in rows:
        cells = []
        for idx, cell in enumerate(row):
            numeric = idx >= 2 and cell.replace(",", "").isdigit()
            cells.append(pad(cell, widths[idx], left=numeric))
        click.echo("  ".join(cells))


@usage_group.command("report", cls=AgentFriendlyCommand)
@click.option("--day", "day", default=None, help="只看这一天（YYYY-MM-DD）")
@click.option("--month", "month", default=None, help="看这个月（YYYY-MM）")
@click.option(
    "--by",
    "by_view",
    type=click.Choice(sorted(AGGREGATE_KEYS)),
    default="source",
    show_default=True,
    help="按什么分组",
)
@click.option("--json", "json_output", is_flag=True, help="输出 JSON")
def usage_report(day: str | None, month: str | None, by_view: str, json_output: bool) -> None:
    """出用量日报（默认今天、按来源）。

    \b
    frago usage report --day 2026-12-02 --by source     # 服务商视角
    frago usage report --day 2026-12-02 --by employee   # 谁花的
    frago usage report --month 2026-12 --by day         # 逐日
    """
    day, month = _scope(day, month)
    rows = [
        row
        for row in dedup(iter_rows())
        # 全 0 的记录不是调用（claude 的 <synthetic> 占位就是它），账里可能还留着早期落下的
        # 几行，摆进日报只会让人以为"有 4 次空转调用"。
        if int(row.get("total") or 0) > 0 and _row_in_scope(row, day, month)
    ]
    mimo_rows = [row for row in rows if _is_mimo(row)]
    ledger_rows = [row for row in rows if not _is_mimo(row)]
    buckets = aggregate(ledger_rows, by=by_view)
    totals = aggregate(rows, by="day") if rows else {}
    grand_total = sum(bucket["total"] for bucket in totals.values())
    grand_calls = sum(bucket["calls"] for bucket in totals.values())

    payload: dict[str, Any] = {
        "scope": {"day": day, "month": month},
        "by": by_view,
        "rows": list(buckets.values()),
        "totals": {"total": grand_total, "calls": grand_calls},
        "mimo": {
            "rows": len(mimo_rows),
            "total": sum(int(r.get("total") or 0) for r in mimo_rows),
            "note": MIMO_NOTE,
        },
    }

    if json_output:
        click.echo(json.dumps(payload, ensure_ascii=False, indent=2))
        return

    scope_label = day or f"{month} 全月"
    click.echo(f"用量日报 · {scope_label} · {_VIEW_LABELS.get(by_view, by_view)}")
    click.echo("")

    if not rows:
        click.echo("账本里这段时间没有记录。")
        click.echo("  先回填：frago usage backfill")
        return

    table_rows: list[list[str]] = []
    if by_view == "source":
        headers = ["来源", "模型", "服务商", "次数", *_FIELD_HEADERS, "合计"]
        for bucket in buckets.values():
            tokens = _fmt_tokens(bucket)
            table_rows.append(
                [
                    str(bucket.get("kernel") or "-"),
                    str(bucket.get("model") or "-"),
                    str(bucket.get("provider") or "-"),
                    f"{bucket['calls']:,}",
                    *(f"{tokens[field]:,}" for field in USAGE_FIELDS),
                    f"{bucket['total']:,}",
                ]
            )
    elif by_view == "employee":
        headers = ["员工", "会话", "次数", *_FIELD_HEADERS, "合计"]
        for bucket in buckets.values():
            tokens = _fmt_tokens(bucket)
            table_rows.append(
                [
                    str(bucket.get("employee") or "(未归属)"),
                    f"{bucket.get('sessions', 0):,}",
                    f"{bucket['calls']:,}",
                    *(f"{tokens[field]:,}" for field in USAGE_FIELDS),
                    f"{bucket['total']:,}",
                ]
            )
    else:
        headers = [_VIEW_LABELS.get(by_view, by_view), "会话", "次数", *_FIELD_HEADERS, "合计"]
        for bucket in buckets.values():
            tokens = _fmt_tokens(bucket)
            label = next(
                (
                    str(bucket.get(name) or "-")
                    for name in AGGREGATE_KEYS[by_view]
                    if bucket.get(name) is not None
                ),
                "-",
            )
            table_rows.append(
                [
                    label,
                    f"{bucket.get('sessions', 0):,}",
                    f"{bucket['calls']:,}",
                    *(f"{tokens[field]:,}" for field in USAGE_FIELDS),
                    f"{bucket['total']:,}",
                ]
            )
    _print_table(headers, table_rows)
    click.echo("")
    click.echo(f"合计 {grand_total:,} token / {grand_calls:,} 次调用（已按 id 去重）")
    if mimo_rows:
        click.echo(
            f"mimo（hook 判读 / LightAgent / observer）：{len(mimo_rows):,} 行 / "
            f"{sum(int(r.get('total') or 0) for r in mimo_rows):,} token"
        )
    else:
        click.echo(f"mimo（hook 判读 / LightAgent / observer）：{MIMO_NOTE}")
    click.echo("注：agy 的 cache_creation 恒 0 是上游不报，不是没花。")


@usage_group.command("sources", cls=AgentFriendlyCommand)
@click.option("--json", "json_output", is_flag=True, help="输出 JSON")
def usage_sources(json_output: bool) -> None:
    """每个源覆盖到什么程度（文件数 / 已入账行数 / 被压缩的会话）。"""
    from frago.session.usage_ingest import sources

    report = sources()
    if json_output:
        click.echo(json.dumps({"sources": report, "ledger_off": disabled()}, ensure_ascii=False, indent=2))
        return

    click.echo("用量账本覆盖情况")
    click.echo("")
    headers = ["源", "文件", "已入账行", "会话", "合计 token", "首次", "末次"]
    table_rows = [
        [
            entry["source"],
            f"{entry['files']:,}",
            f"{entry['ledger_rows']:,}",
            f"{entry['ledger_sessions']:,}",
            f"{entry['ledger_tokens']:,}",
            str(entry.get("first_ts") or "-"),
            str(entry.get("last_ts") or "-"),
        ]
        for entry in report
    ]
    _print_table(headers, table_rows)
    click.echo("")
    for entry in report:
        if entry.get("backfill_gap"):
            click.echo(f"{entry['source']}：{entry['backfill_gap']}")
    click.echo(f"mimo（hook 判读 / LightAgent / observer / ask）：{MIMO_NOTE}")
    if disabled():
        click.echo("[!] FRAGO_USAGE_LEDGER=off：写账已关，读账照常。")


@usage_group.command("backfill", cls=AgentFriendlyCommand)
@click.option("--dry-run", "dry_run", is_flag=True, help="只算会写多少行，不落盘")
@click.option("--json", "json_output", is_flag=True, help="输出 JSON")
def usage_backfill(dry_run: bool, json_output: bool) -> None:
    """把 agy / claude / coreagent 的转录回填进账本（重跑幂等）。

    \b
    frago usage backfill --dry-run    # 先看会写多少行
    frago usage backfill              # 落盘；再跑一遍行数不变
    """
    from frago.session.usage_ingest import run

    summary = run(full=True, dry_run=dry_run)
    if json_output:
        click.echo(json.dumps(summary, ensure_ascii=False, indent=2))
        return
    if summary.get("disabled"):
        click.echo("FRAGO_USAGE_LEDGER=off：账本写入已关，什么都没写。")
        return
    click.echo(f"账本：{summary['ledger']}")
    click.echo(f"游标：{summary['state']}")
    click.echo(f"文件：{summary['files_scanned']:,} 个")
    click.echo(f"读到带用量的调用：{summary['rows_read']:,} 条")
    click.echo(f"已在账本里（跳过去重）：{summary['rows_skipped']:,} 条")
    verb = "将要写入" if dry_run else "写入"
    click.echo(f"{verb}：{summary['rows_appended']:,} 行")
    for source, per in summary["per_source"].items():
        click.echo(
            f"  {source:<10} 文件 {per['files']:>4}  读到 {per['rows_read']:>7}  "
            f"新增 {per['rows_appended']:>7}  跳过 {per['rows_skipped']:>7}"
        )
    if dry_run:
        click.echo("（--dry-run：账本与游标都没动）")
