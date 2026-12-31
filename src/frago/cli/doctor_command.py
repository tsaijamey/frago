"""CLI command: ``frago doctor`` — unified read-only bare-machine diagnostics."""

from __future__ import annotations

import json

import click

from frago.cli.agent_friendly import AgentFriendlyCommand
from frago.init.doctor import run_diagnostics


@click.command("doctor", cls=AgentFriendlyCommand)
@click.option(
    "--json",
    "as_json",
    is_flag=True,
    help="Output machine-readable JSON diagnostics snapshot",
)
@click.option(
    "--port",
    type=int,
    default=None,
    help="Override default server port to probe",
)
def doctor(as_json: bool = False, port: int | None = None) -> None:
    """Run read-only bare-machine environment diagnostics.

    Checks uv, Python >=3.13, built-in frago-core, model profiles, server port
    and discovery file, user-level autostart, proxy settings, Chrome for
    Testing, Windows Smart App Control, and Linux AppArmor userns.
    """
    report = run_diagnostics(port=port)

    if as_json:
        click.echo(json.dumps(report, ensure_ascii=False, indent=2))
        return

    checks = report["checks"]
    status = report["overall_status"]
    color = {
        "healthy": "green",
        "needs_setup": "cyan",
        "degraded": "yellow",
        "error": "red",
    }.get(status, "white")

    click.echo(f"Frago Doctor (v{report['frago_version']})")
    click.echo(f"Status: {click.style(status, fg=color, bold=True)}")
    click.echo()

    def _row(label: str, ok: bool, detail: str) -> None:
        mark = click.style("✓", fg="green") if ok else click.style("✗", fg="red")
        click.echo(f"  {mark} {label:<18} {detail}")

    uv_c = checks["uv"]
    _row("uv", uv_c["ok"], f"{uv_c['version'] or 'installed'} ({uv_c['path']})" if uv_c["installed"] else "not found")

    py_c = checks["python"]
    _row("Python", py_c["ok"], f"{py_c['version']} (required {py_c['required_version']})")

    core_c = checks["frago_core"]
    _row("frago-core", core_c["ok"], core_c["path"] or (core_c["error"] or "not found"))

    prof_c = checks["profiles"]
    _row(
        "Model profiles",
        prof_c["ok"],
        f"{prof_c['configured_count']} configured" if prof_c["ok"] else "not configured yet",
    )

    srv_c = checks["server"]
    srv_detail = (
        f"running on {srv_c['url']} (PID {srv_c['pid']})"
        if srv_c["running"]
        else (
            f"stopped (port {srv_c['default_port']} free)"
            if srv_c["port_available"]
            else f"stopped (port {srv_c['default_port']} occupied by {srv_c['port_conflict']})"
        )
    )
    _row("Server", srv_c["ok"], srv_detail)

    auto_c = checks["autostart"]
    _row(
        "Autostart",
        True,
        f"{'enabled' if auto_c['enabled'] else 'disabled'} ({auto_c['platform']})"
        if auto_c["supported"]
        else f"unsupported ({auto_c['error']})",
    )

    cft_c = checks["cft"]
    _row("Browser (CfT)", True, "installed (optional)" if cft_c["installed"] else "not installed (on-demand)")

    kernels_readiness = report.get("kernels_readiness") or {}
    if isinstance(kernels_readiness, dict) and kernels_readiness:
        click.echo()
        click.echo("Managed Kernels Startup Readiness:")
        for kernel_id, entry in kernels_readiness.items():
            k_status = str(entry.get("status") or "probe_error")
            k_label = str(entry.get("display_name") or kernel_id)
            k_ok = k_status in {"ready", "needs_auto_prepare"}
            extra = ""
            if k_status == "needs_auto_prepare":
                actions = entry.get("auto_prepare_actions") or []
                extra = f" (auto-prepare on launch: {', '.join(actions)})" if actions else " (auto-prepare on launch)"
            elif k_status == "blocked_human_action":
                reasons = entry.get("blocking_reasons") or []
                extra = f" ({', '.join(reasons)})" if reasons else ""
            _row(k_label, k_ok, f"{k_status}{extra}")

    issues = report["issues"]
    if issues:
        click.echo()
        click.echo("Findings:")
        for item in issues:
            sev = item["severity"].upper()
            sev_color = "red" if sev == "ERROR" else ("yellow" if sev == "WARNING" else "cyan")
            click.echo(f"  [{click.style(sev, fg=sev_color)}] {item['summary']}")
            click.echo(f"    -> {item['remediation']}")
