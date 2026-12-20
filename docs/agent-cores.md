[简体中文](agent-cores.zh-CN.md) · [README](../README.md)

# Agent Cores: Swappable Execution Kernels

frago assigns an execution kernel to each digital employee. The job, rules, knowledge domains, and ledger stay in place when the kernel changes. frago does not lock you to any vendor.

Five kernels are active today: the built-in `CoreAgent`, `Claude Code`, `Codex`, `OpenCode`, and `Antigravity (agy)`. All five can be activated with a `frago profile` connection. `CoreAgent` is the default because it runs without any external CLI.

## Five Active Kernels

| Kernel | Position | External CLI | Native login | Profile activation | Recommended posts |
|---|---|---|---|---|---|
| **CoreAgent** | Built-in default (Tier 1) | None | Your own Anthropic-compatible API key | ✅ | Daily work, scheduled jobs, zero-setup posts |
| **Claude Code** | External (Tier 1) | `claude` | Anthropic account | ✅ | Heavy software engineering |
| **Codex** | External (Tier 1) | `codex` | OpenAI account | ✅ | OS-sandboxed work and ChatGPT workflows |
| **OpenCode** | External (Tier 2) | `opencode` | Provider accounts | ✅ | Plugin-heavy or embedded use |
| **Antigravity (`agy`)** | External (Tier 2) | `agy` | Google account | ✅ | Gemini and Antigravity workflows |

Every kernel shares the same digital employee layer. A post keeps its role type, discipline, data slots, and recipes when you swap the kernel underneath it.

## Built-In CoreAgent

`CoreAgent` is the default kernel. It ships as a precompiled `frago-core` binary under `src/frago/bin/<platform>/` for `darwin-arm64`, `darwin-x86_64`, `linux-x86_64`, and `windows-x86_64`. A new machine can run an employee without installing any external CLI.

`CoreAgent` talks directly to the Anthropic-compatible endpoint and API key stored in your profile. It does not require an Anthropic account or a vendor login.

It runs in two modes:

- `--mode agent` runs the full tool loop and keeps sessions under `~/.frago/coreagent/sessions/`.
- `--mode chat` runs without tools and leaves no session record. frago uses it for short text and JSON generation.

```bash
# Check the two global kernel slots
frago profile default

# Pin the main slot to the built-in kernel
frago profile default main coreagent

# Invoke an employee on its configured kernel
frago employee invoke personal-assistant "summarize today's todos"
```

## Global Dual Slots

Global kernel selection has two slots in `~/.frago/config.json`:

| Slot | Field | Default | Meaning |
|---|---|---|---|
| Main | `main_agent_kernel` | `coreagent` | Kernel for main sessions and owner-driven work |
| Worker | `worker_agent_kernel` | `follow_main` | Kernel for worker sessions; follows the main slot by default |

`agent_core` remains a legacy alias of `main_agent_kernel`. Reading either field yields the same kernel.

```bash
# Set the main slot to Codex
frago profile default main codex

# Let workers follow the main slot
frago profile default worker follow

# Give workers their own kernel
frago profile default worker opencode
```

When the selected kernel is unavailable on the machine, frago exits with code `3` and prints a repair hint. It never swaps in another kernel silently.

## Per-Employee Kernel Binding

A digital employee carries its own kernel binding. Use `hire` to set the binding at creation and `bind` to change the kernel later.

```bash
# Hire a post pinned to Codex
frago employee hire report-writer \
  --title "Report Writer" \
  --role-type execution \
  --kernel codex \
  --kernel-mode pinned

# Hire a post that follows the global main slot
frago employee hire daily-ops \
  --title "Daily Ops" \
  --role-type execution \
  --kernel-mode follow_main

# Change only the kernel bound to an existing post
frago employee bind report-writer --kernel claude
```

`--kernel-mode` belongs to `employee hire` only. `employee bind` accepts `--kernel` and has no `--kernel-mode` option.

An execution employee can start a same-role clone on a different kernel for one session:

```bash
# Dispatched from inside an execution employee session (depth=1 cap)
frago employee clone --agent-type codex --label "schema-review" "review the schema change"
```

`--agent-type` applies to this clone only. It does not rewrite the post binding. Clones cannot start further clones.

## Seven Capability Facets

The ontology models multi-kernel support through seven orthogonal capability facets. Each facet has an adaptation level: `native`, `adapted`, or `fallback`.

| Facet | Covers |
|---|---|
| `identity_probe` | Locate the kernel binary and confirm its identity |
| `lifecycle_action` | Launch, submit input, clear input, and detect ready or done state |
| `transcript_sync` | Read and parse session transcripts, completion probes, and transcript source |
| `awaiting_input_probe` | Detect whether the kernel is waiting for human input |
| `busy_probe` | Detect whether a turn is still running |
| `context_watermark` | Track context usage against known model limits |
| `hook_injection` | Inject rules and context through hooks and activate profiles |

Facets 1–4:

| Facet | CoreAgent | Claude Code | Codex | OpenCode | Antigravity |
|---|---|---|---|---|---|
| `identity_probe` | native | native | adapted | adapted | adapted |
| `lifecycle_action` | native | native | native | native | native |
| `transcript_sync` | native | native | adapted | adapted | adapted |
| `awaiting_input_probe` | adapted | adapted | adapted | fallback | fallback |

Facets 5–7:

| Facet | CoreAgent | Claude Code | Codex | OpenCode | Antigravity |
|---|---|---|---|---|---|
| `busy_probe` | native | native | adapted | adapted | adapted |
| `context_watermark` | native | native | adapted | adapted | adapted |
| `hook_injection` | native | native | adapted | adapted | adapted |

One capability boundary belongs to the kernel itself. Rules that match `Edit`, `Write`, or a file path do not fire on Codex, because Codex edits files through `apply_patch` and the hook payload has no `file_path`. Rules that match shell commands work as usual.

## Rules and Hooks Across Kernels

You write a hook rule once. Each driver translates it into the kernel's own hook mechanism.

| Rule matches | Claude Code | Codex | OpenCode | Antigravity | CoreAgent |
|---|---|---|---|---|---|
| Shell command | Command hook | Command hook | Plugin hook | `agy-hook` shim | Native hook |
| `Edit`, `Write`, file path | Command hook | No matching payload field | Plugin hook | `agy-hook` shim | Native hook |
| Context injection | Command hook stdout | Command hook stdout | Plugin prompt rewrite | `agy-hook` shim | Native hook |

The Codex row is the one gap in the matrix. Use shell-command rules for guards that must hold on every kernel. Path rules still work on Claude Code, OpenCode, Antigravity, and CoreAgent.

## Session Workbench and Mixed Teams

The session workbench shows sessions from all five kernels in one list. Filter by kernel when you need a narrower view.

```bash
# List sessions from every kernel
frago session list --agent-type all

# List only CoreAgent sessions
frago session list --agent-type coreagent
```

`--agent-type` accepts `claude`, `opencode`, `codex`, `coreagent`, `agy`, and `all`. `frago session search` scans the `claude`, `opencode`, and `codex` stores.

A team can mix kernels freely. A research post on CoreAgent can hand work to a coding post on Claude Code, and the ledger records both turns under the same team. The owner sees one inbox, one ledger, and one set of rules.

## Profile Activation

All five kernels are profile activation targets. `AGENT_TARGETS` contains `claude`, `opencode`, `codex`, `agy`, and `coreagent`.

```bash
# List saved API profiles with keys masked
frago profile list

# Show activation targets and their local status
frago profile targets

# Bind the main role to a connection and write the chosen kernel config
frago profile bind main "OpenRouter Kimi K3" --target claude --target codex
```

`coreagent` stores its connection in the Frago profile store. The four external kernels write their own configuration files. Profile activation is scoped: you choose which kernels receive the change, and unchecking a kernel restores its pre-frago state.

`--use-profile` overrides the connection for one session. The one-shot `--model`, `--endpoint`, and `--api-key` flags only write `ANTHROPIC_*` variables. Claude Code and Codex map them into launch arguments; OpenCode and Antigravity ignore them. Use `--use-profile` for those two.

## Choosing a Kernel

| Post type | Recommended kernel | Reason |
|---|---|---|
| General assistant, scheduled checks, zero-setup posts | `coreagent` | No external CLI; direct connection to your own API key |
| Deep software engineering | `claude` | Rich tooling, skills, plugins, and subagents |
| Isolated code execution | `codex` | Operating-system sandbox with approval policies |
| Plugin-heavy or embedded workflows | `opencode` | In-process JS plugins, server, Web UI, and ACP |
| Gemini or Antigravity workflows | `agy` | Native access to the Antigravity toolchain |

You can mix kernels inside one team. The session workbench lists sessions from all kernels in one view, and hook rules are written once and translated by each driver.

## Extending Agent Drivers

Every external kernel implements the `AgentDriver` contract in `src/frago/agent_driver/driver.py`. See [Extending Agent Drivers](developer.md#extending-agent-drivers) for the contract classes, registration path, and tests.

## External CLI Architecture Differences

<details>
<summary>External CLI architecture differences (4 tools)</summary>

These notes cover architecture and protocol shape. Volatile subcommand flags change with upstream releases and are not tracked here. Run `frago book` or the CLI help on the installed version when you need exact flags.

| Area | Claude Code | Codex | OpenCode | Antigravity (`agy`) |
|---|---|---|---|---|
| Permission model | Policy modes and tool allowlists | OS sandbox levels × approval policy | Rule table of action, resource, and result | Policy modes with sandbox switch |
| Extension model | External command hooks with JSON pipes | External command hooks with JSON pipes | In-process JavaScript plugin modules | Command hooks through `frago agy-hook` dialect shim |
| Configuration surface | Settings JSON plus environment variables | One `config.toml` shared across CLI and IDE clients | JSON config plus session environment overrides | Own config files |
| Session storage | Append-only JSONL per project | Append-only JSONL rollout files | SQLite session tables | Append-only JSONL transcript |
| Completion signal | Terminal record in the transcript | Structured turn completion event | Assistant message with completion time | Final reply after the last user input |
| Notable protocol shape | Hook payload and stdout vocabulary shared with Codex | Hook protocol shaped like Claude Code; patch-based edits | Plugin hooks can rewrite prompts, parameters, and tool output | camelCase hook payload with its own decision shapes |

</details>

## Kernel Selection Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| Session exits with code `3` | Selected kernel is not installed | Install the CLI, or set the slot back to `coreagent` |
| `--model` has no effect on OpenCode or Antigravity | One-shot flags only write `ANTHROPIC_*` | Use `--use-profile` |
| `employee bind` rejects `--kernel-mode` | The option belongs to `employee hire` only | Pass `--kernel` to `bind`; set the mode at hire time |
| Workers ignore a main-slot change | The worker slot is set to a fixed kernel | Run `frago profile default worker follow` |
| Path rules never fire on Codex | Codex edits through `apply_patch` without `file_path` | Write shell-command rules instead |

## Related

- [Concepts](concepts.md) — digital employees, shared context, recipes, and guardrails
- [User Guide](user-guide.md) — daily commands and cockpit navigation
- [Recipes](recipes.md) — zero-token deterministic execution
- [Developer Guide](developer.md) — source map and driver contract
