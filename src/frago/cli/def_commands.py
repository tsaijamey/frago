"""frago def — knowledge domain management commands.

Provides:
  frago def add/list/remove    — manage domains
  frago <domain> find/schema/save — dynamic per-domain commands
"""

import json
import logging

import click

from .agent_friendly import AgentFriendlyCommand, AgentFriendlyGroup

logger = logging.getLogger(__name__)


# ── frago def ── static command group ──────────────────────────────────


@click.group(name="def", cls=AgentFriendlyGroup, invoke_without_command=True)
@click.pass_context
def def_group(ctx):
    """Manage structured knowledge domains."""
    if ctx.invoked_subcommand is not None:
        return

    # Bare invocation: show domain list
    from frago.def_.registry import list_domains

    domains = list_domains()
    if not domains:
        click.echo("No registered domains.\n")
        click.echo("Register one:")
        click.echo('  frago def add <name> --purpose "..." --schema \'{"fields": [...]}\'')
        return

    click.echo(f"\nRegistered domains ({len(domains)}):\n")
    # Table header
    click.echo(f"  {'NAME':<24s} {'DOCS':>4s}   PURPOSE")
    click.echo("  " + "-" * 70)
    for d in domains:
        click.echo(f"  {d['name']:<24s} {d['docs']:>4d}   {d['purpose']}")

    click.echo("\nUsage:")
    first = domains[0]["name"]
    click.echo(f"  frago {first} find                          List all documents")
    click.echo(f"  frago {first} find -- --tags=<value>        Filter by tag")
    click.echo(f"  frago {first} find -- --name=<doc>          Show single doc with entries")
    click.echo(f"  frago {first} save --name=<doc> \\")
    click.echo("    --data='{\"tags\": [\"a\", \"b\"]}' \\")
    click.echo("    --content '[\"knowledge entry 1\", \"entry 2\"]'")
    click.echo(f"  frago {first} schema                        Show queryable fields")
    click.echo("  frago def add <name> --purpose \"...\" --schema '{\"fields\": [...]}'")
    click.echo("  frago def remove <name>                     Unregister (keeps files)")
    click.echo("  frago def search \"<query>\" [--json]         Search across all/selected domains")
    click.echo("  frago def pack -d <domain> [-q \"<query>\"]   Volume-aware deterministic evidence pack")
    click.echo("  frago def recall \"<query>\" [--json]         3-layer concurrent fan-out (def+data+book)")
    click.echo("  frago def ask \"<query>\" [--json]            4-form gate + <=0.2s ack + single-turn fast answer")


@def_group.command(name="add", cls=AgentFriendlyCommand)
@click.argument("name")
@click.option("--purpose", required=True, help="Domain purpose (used for convergence decisions)")
@click.option("--schema", "schema_json", required=True, help="Schema JSON: {\"fields\": [...]}")
def def_add(name: str, purpose: str, schema_json: str):
    """Register a new knowledge domain."""
    from frago.def_.registry import add_domain

    # Check name conflicts with built-in commands
    from .main import cli as main_cli

    builtin_names = set()
    try:
        ctx = click.Context(main_cli)
        builtin_names = set(main_cli.list_commands(ctx))
    except Exception:
        pass

    if name in builtin_names:
        raise click.ClickException(
            f"Name conflicts with built-in command: '{name}'. Choose a different name."
        )

    try:
        schema = json.loads(schema_json)
    except json.JSONDecodeError as e:
        raise click.ClickException(f"Invalid schema JSON: {e}") from None

    # Ensure source_format defaults to yaml-frontmatter
    if "source_format" not in schema:
        schema["source_format"] = "yaml-frontmatter"

    try:
        domain_dir = add_domain(name, purpose, schema)
    except ValueError as e:
        raise click.ClickException(str(e)) from None

    click.echo(f"Registered domain '{name}'.")
    click.echo(f"Path: {domain_dir}")
    click.echo("\nNext steps:")
    click.echo(f"  frago {name} schema       View queryable fields")
    click.echo(f"  frago {name} save ...     Save first document")
    click.echo("  frago def list            See all domains")


@def_group.command(name="list", cls=AgentFriendlyCommand)
def def_list():
    """List all registered domains."""
    from frago.def_.registry import list_domains

    domains = list_domains()
    if not domains:
        click.echo("No registered domains.")
        click.echo('  frago def add <name> --purpose "..." --schema \'{"fields": [...]}\'')
        return

    click.echo(f"\n{'NAME':<24s} {'DOCS':>4s}   {'CREATED':<12s} PURPOSE")
    click.echo("-" * 80)
    for d in domains:
        click.echo(
            f"{d['name']:<24s} {d['docs']:>4d}   {d['created']:<12s} {d['purpose']}"
        )


@def_group.command(name="remove", cls=AgentFriendlyCommand)
@click.argument("name")
def def_remove(name: str):
    """Unregister a domain (files are kept)."""
    from frago.def_.registry import remove_domain

    try:
        remove_domain(name)
    except ValueError as e:
        raise click.ClickException(str(e)) from None

    click.echo(f"Unregistered domain '{name}'. Files in ~/.frago/books/{name}/ are kept.")


@def_group.command(name="search", cls=AgentFriendlyCommand)
@click.argument("query")
@click.option(
    "-d",
    "--domain",
    "domains",
    multiple=True,
    help="Limit search to specific domain(s) (repeatable or comma-separated)",
)
@click.option("--limit", type=int, default=20, show_default=True, help="Max hits to return")
@click.option("--json", "as_json", is_flag=True, help="Output machine-readable JSON")
def def_search(query: str, domains: tuple[str, ...], limit: int, as_json: bool):
    """Cross-domain deterministic full-text & metadata search (read-only)."""
    from frago.def_.fast_query import search_domains
    from frago.ontology.contracts import ActionContractError

    expanded_domains: list[str] = []
    for item in domains:
        expanded_domains.extend(d.strip() for d in item.split(",") if d.strip())

    try:
        result = search_domains(
            query,
            domains=expanded_domains or None,
            limit=limit,
        )
    except (ActionContractError, ValueError) as exc:
        raise click.ClickException(str(exc)) from None

    if as_json:
        click.echo(json.dumps(result, ensure_ascii=False, indent=2, default=str))
        return

    hits = result["hits"]
    if not hits:
        click.echo(
            f"No matching documents across {result['total_domains_searched']} domains "
            f"({result['total_docs_scanned']} docs scanned in {result['duration_ms']}ms)."
        )
        return

    click.echo(
        f"Found {result['total_hits']} hits across {result['total_domains_searched']} domains "
        f"(showing {result['shown_hits']}, {result['duration_ms']}ms):\n"
    )
    for idx, h in enumerate(hits, start=1):
        fields_str = ",".join(h["matched_fields"])
        click.echo(
            f"{idx:>2d}. [{h['domain']}/{h['name']}]({h['file_uri']}) "
            f"score={h['score']} (~{h['estimated_tokens']} tok, matched={fields_str})"
        )
        if h["snippet"]:
            click.echo(f"    {h['snippet']}")


@def_group.command(name="pack", cls=AgentFriendlyCommand)
@click.option(
    "-d",
    "--domain",
    "domains",
    multiple=True,
    help="Domain(s) to pack (repeatable or comma-separated)",
)
@click.option("-q", "--query", default="", help="Optional query for routing and relevance filtering")
@click.option("--max-tokens", type=int, default=None, help="Conservative Tok/1.5 upper budget")
@click.option(
    "--cache-reuse",
    is_flag=True,
    help="Allow full concatenation for medium domains (30k-50k) in cache-warm sessions (never overrides >50k cap)",
)
@click.option(
    "--data-slot",
    "data_slots",
    multiple=True,
    help="Include bounded slices from a data slot directory (hard-capped <=25k tokens)",
)
@click.option("--json", "as_json", is_flag=True, help="Output machine-readable JSON")
def def_pack(
    domains: tuple[str, ...],
    query: str,
    max_tokens: int | None,
    cache_reuse: bool,
    data_slots: tuple[str, ...],
    as_json: bool,
):
    """Volume-aware deterministic evidence packer (Tok/1.5, hard-capped for >50k & data slots)."""
    from frago.def_.fast_query import pack_evidence
    from frago.ontology.contracts import ActionContractError

    expanded_domains: list[str] = []
    for item in domains:
        expanded_domains.extend(d.strip() for d in item.split(",") if d.strip())

    try:
        result = pack_evidence(
            domains=expanded_domains or None,
            query=query,
            max_tokens=max_tokens,
            cache_reuse=cache_reuse,
            data_slots=list(data_slots) or None,
        )
    except (ActionContractError, ValueError) as exc:
        raise click.ClickException(str(exc)) from None

    if as_json:
        click.echo(json.dumps(result, ensure_ascii=False, indent=2, default=str))
        return

    click.echo(
        f"[pack] tier={result['tier']} packed={result['packed_tokens']:,}/{result['budget_tokens']:,} "
        f"Tok/1.5 (raw={result['raw_tokens']:,}, docs={result['included_docs']}/{result['total_docs']}, "
        f"{result['duration_ms']}ms)"
    )
    if result["truncated_notice"]:
        click.echo(f"[notice] {result['truncated_notice']}")
    if result["bundle_text"]:
        click.echo("")
        click.echo(result["bundle_text"])


@def_group.command(name="recall", cls=AgentFriendlyCommand)
@click.argument("query")
@click.option(
    "-d",
    "--domain",
    "domains",
    multiple=True,
    help="Optional domain filter for the conclusion layer",
)
@click.option(
    "--include-sessions",
    is_flag=True,
    help="Also fan out to deterministic `session search --no-expand`",
)
@click.option(
    "--max-tokens",
    type=int,
    default=25_000,
    show_default=True,
    help="Token budget cap (Tok/1.5, hard-locked <= 25,000)",
)
@click.option("--json", "as_json", is_flag=True, help="Output machine-readable JSON")
def def_recall(
    query: str,
    domains: tuple[str, ...],
    include_sessions: bool,
    max_tokens: int,
    as_json: bool,
):
    """3-layer concurrent local fan-out recall (def + context data: + book [+ session --no-expand])."""
    from frago.def_.fast_query import recall_multilayer
    from frago.ontology.contracts import ActionContractError

    expanded_domains: list[str] = []
    for item in domains:
        expanded_domains.extend(d.strip() for d in item.split(",") if d.strip())

    try:
        result = recall_multilayer(
            query,
            domains=expanded_domains or None,
            include_sessions=include_sessions,
            max_tokens=max_tokens,
        )
    except (ActionContractError, ValueError) as exc:
        raise click.ClickException(str(exc)) from None

    if as_json:
        click.echo(json.dumps(result, ensure_ascii=False, indent=2, default=str))
        return

    layers = result["layers"]
    click.echo(
        f"[recall] candidates={result['total_candidates']} packed={result['packed_tokens']:,}/"
        f"{result['budget_tokens']:,} Tok/1.5 ({result['duration_ms']}ms) | "
        f"def={layers['def']['hits']} data={layers['data']['hits']} "
        f"book={layers['book']['hits']} session={layers['session']['hits']}"
    )
    if result["truncated_notice"]:
        click.echo(f"[notice] {result['truncated_notice']}")
    for idx, c in enumerate(result["citations"][:20], start=1):
        click.echo(f"{idx:>2d}. [{c['layer']}:{c['domain']}/{c['name']}]({c['file_uri']})")


@def_group.command(name="ask", cls=AgentFriendlyCommand)
@click.argument("prompt")
@click.option(
    "-d",
    "--domain",
    "domains",
    multiple=True,
    help="Optional domain(s) to target",
)
@click.option(
    "--include-sessions",
    is_flag=True,
    help="Include deterministic session search (--no-expand) in fan-out",
)
@click.option(
    "--max-tokens",
    type=int,
    default=25_000,
    show_default=True,
    help="Evidence token budget (Tok/1.5)",
)
@click.option(
    "--timeout",
    "timeout_s",
    type=float,
    default=25.0,
    show_default=True,
    help="Total time budget in seconds (<= 60)",
)
@click.option(
    "--no-llm",
    is_flag=True,
    help="Return deterministic packed citations without invoking lightagent",
)
@click.option("--cache-reuse", is_flag=True, help="Allow 30k-50k cache-warm full concatenation")
@click.option(
    "--data-slot",
    "data_slots",
    multiple=True,
    help="Optional data slot path(s) to include under <=25k cap",
)
@click.option("--json", "as_json", is_flag=True, help="Output machine-readable JSON")
def def_ask(
    prompt: str,
    domains: tuple[str, ...],
    include_sessions: bool,
    max_tokens: int,
    timeout_s: float,
    no_llm: bool,
    cache_reuse: bool,
    data_slots: tuple[str, ...],
    as_json: bool,
):
    """4-form gate + <=0.2s orchestrator ack + read-only single-turn fast answer."""
    from frago.def_.fast_response import AckReceipt, run_fast_response
    from frago.ontology.contracts import ActionContractError

    expanded_domains: list[str] = []
    for item in domains:
        expanded_domains.extend(d.strip() for d in item.split(",") if d.strip())

    def _emit_ack(ack: AckReceipt) -> None:
        if not as_json:
            click.echo(ack.message, err=True)

    try:
        result = run_fast_response(
            prompt,
            domains=expanded_domains or None,
            include_sessions=include_sessions,
            max_tokens=max_tokens,
            timeout_s=timeout_s,
            use_llm=not no_llm,
            cache_reuse=cache_reuse,
            data_slots=list(data_slots) or None,
            on_ack=_emit_ack,
        )
    except (ActionContractError, ValueError) as exc:
        raise click.ClickException(str(exc)) from None

    if as_json:
        click.echo(json.dumps(result, ensure_ascii=False, indent=2, default=str))
        return

    gate = result["gate"]
    if gate["route_tier"] != "tier2_fast_readonly":
        click.echo(
            f"[gate] form={gate['detected_form']} -> route={gate['route_tier']} "
            f"(allow_write={gate['allow_write']}): {gate['reason']}"
        )
        return

    click.echo(result["answer"])
    if result["relay_decision"] == "stop_for_confirmation" and result.get("confirmation_card"):
        card = result["confirmation_card"]
        click.echo(f"\n[两段接力 · 待确认] {card['question']}（原因：{card['why']}）")
    elif result["relay_decision"] == "hot_handoff_ready" and result.get("hot_handoff_payload"):
        hp = result["hot_handoff_payload"]
        click.echo(
            f"\n[两段接力 · 热传递就绪] 前段证据已打包（{hp['packed_tokens']} tok，"
            f"{len(hp['citations'])} 处出处，skip_full_retrieval=True），可直接启动后段：{hp['action_segment']}"
        )


# ── Dynamic domain command group builder ───────────────────────────────


def build_command_group(domain_name: str, definition: dict) -> click.Group:
    """Build a dynamic Click command group for a registered domain.

    Returns a group with find/schema/save subcommands.
    """
    schema = definition.get("schema", {})
    purpose = definition.get("purpose", "")

    @click.group(
        name=domain_name,
        cls=AgentFriendlyGroup,
        invoke_without_command=True,
    )
    @click.pass_context
    def domain_group(ctx):
        if ctx.invoked_subcommand is not None:
            return

        # Bare invocation: show domain info
        from frago.def_.query_engine import get_schema_display
        from frago.def_.registry import get_domain_dir

        domain_dir = get_domain_dir(domain_name)
        doc_count = len(list(domain_dir.glob("*.md"))) if domain_dir.exists() else 0

        click.echo(f"\nDomain: {domain_name}")
        click.echo(f"Purpose: {purpose}")
        click.echo(f"Documents: {doc_count}")
        click.echo("\nSchema:")
        click.echo(get_schema_display(schema))
        click.echo("\nUsage:")
        click.echo(f"  frago {domain_name} find                          List all documents")
        click.echo(f"  frago {domain_name} find -- --name=<doc>          Show single doc with entries")
        click.echo(f"  frago {domain_name} find -- --tags=<value>        Filter by tag")
        click.echo(f"  frago {domain_name} find --count                  Count only")
        click.echo(f"  frago {domain_name} save --name=<doc> \\")
        click.echo("    --data='{\"tags\": [\"a\", \"b\"]}' \\")
        click.echo("    --content '[\"knowledge entry 1\", \"entry 2\"]'")
        click.echo(f"  frago {domain_name} schema                        Show field definitions")

    domain_group.help = purpose

    # ── find ──

    @domain_group.command(name="find", cls=AgentFriendlyCommand)
    @click.option("--fields", default=None, help="Comma-separated field names to display")
    @click.option("--sort-by", default=None, help="Sort by field name")
    @click.option("--desc", is_flag=True, help="Descending sort order")
    @click.option("--limit", type=int, default=None, help="Max results")
    @click.option("--count", is_flag=True, help="Only show count")
    @click.option("--full", is_flag=True,
                  help="Print columns at full width instead of capping them")
    @click.option("-q", "--query", default=None, help="Full-text/metadata substring search within this domain")
    @click.option("--json", "as_json", is_flag=True, help="Output machine-readable JSON with entries")
    @click.argument("filters", nargs=-1)
    @click.pass_context
    def find_cmd(ctx, fields, sort_by, desc, limit, count, full, query, as_json, filters):
        """Query documents in this domain."""
        from frago.def_.query_engine import find, find_structured
        from frago.def_.registry import get_domain_dir

        domain_dir = get_domain_dir(domain_name)

        # Parse filters from --key=value style args
        filter_dict = _parse_filters(filters, ctx)

        if as_json:
            payload = find_structured(
                domain_dir=domain_dir,
                schema=schema,
                filters=filter_dict if filter_dict else None,
                query=query,
                sort_by=sort_by,
                desc=desc,
                limit=limit,
            )
            if count:
                click.echo(json.dumps({"domain": domain_name, "total": payload["total"]}, ensure_ascii=False, default=str))
            else:
                click.echo(json.dumps(payload, ensure_ascii=False, indent=2, default=str))
            return

        fields_list = [f.strip() for f in fields.split(",")] if fields else None

        result = find(
            domain_dir=domain_dir,
            schema=schema,
            filters=filter_dict if filter_dict else None,
            fields=fields_list,
            sort_by=sort_by,
            desc=desc,
            limit=limit,
            count_only=count,
            full=full,
            query=query,
        )
        click.echo(result)

    # ── schema ──

    @domain_group.command(name="schema", cls=AgentFriendlyCommand)
    def schema_cmd():
        """Show queryable fields for this domain."""
        from frago.def_.query_engine import get_schema_display

        click.echo(f"\nDomain: {domain_name}")
        click.echo(f"Purpose: {purpose}")
        click.echo(f"\n{get_schema_display(schema)}")

    # ── save ──

    @domain_group.command(name="save", cls=AgentFriendlyCommand)
    @click.option("--name", "doc_name", required=True, help="Document name (filename without .md)")
    @click.option("--data", "data_json", default=None, help="Frontmatter fields as JSON")
    @click.option("--content", "content_json", default=None, help="Content entries as JSON array")
    def save_cmd(doc_name, data_json, content_json):
        """Save (upsert) a knowledge document."""
        from frago.def_.query_engine import save
        from frago.def_.registry import get_domain_dir

        domain_dir = get_domain_dir(domain_name)

        data = {}
        if data_json:
            try:
                data = json.loads(data_json)
            except json.JSONDecodeError as e:
                raise click.ClickException(f"Invalid --data JSON: {e}") from None

        content = None
        if content_json:
            try:
                content = json.loads(content_json)
                if not isinstance(content, list):
                    raise click.ClickException("--content must be a JSON array")
            except json.JSONDecodeError as e:
                raise click.ClickException(f"Invalid --content JSON: {e}") from None

        try:
            result = save(
                domain_dir=domain_dir,
                schema=schema,
                name=doc_name,
                data=data,
                content=content,
            )
        except ValueError as e:
            raise click.ClickException(str(e)) from None

        click.echo(result)

    return domain_group


def _parse_filters(args: tuple, _ctx: click.Context) -> dict[str, str]:
    """Parse filter arguments like --key=value from remaining args."""
    filters = {}
    for arg in args:
        if arg.startswith("--") and "=" in arg:
            key, value = arg[2:].split("=", 1)
            filters[key] = value
        else:
            # Try to parse as key=value without --
            if "=" in arg:
                key, value = arg.split("=", 1)
                filters[key] = value
    return filters
