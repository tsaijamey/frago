# Core Concepts

English · [简体中文](concepts.zh-CN.md) · [Back to README](../README.md)

frago is a local Agent OS for resident digital employees. This page maps the core entities, how they relate, and the commands that operate them. Every path and command matches v1.5.154.

```mermaid
flowchart TB
    C["Cockpit"] --> E["Digital Employees"]
    E --> P["Resident Post (+R)"]
    E --> K["Swappable Kernels (~R)"]
    K --> K1["CoreAgent"]
    K --> K2["Claude Code / Codex"]
    K --> K3["OpenCode / Antigravity"]
    P --> L["Ledger and Data"]
    L --> D["~/.frago/data"]
    L --> G["Knowledge and Memory"]
    E --> W["Browser and Desktop"]
    E --> R["Zero-Token Recipes"]
    E --> Q["Decision Cards"]
```

The diagram reads top to bottom. You steer from the cockpit; each employee owns a durable post, a ledger, and shared local files, while its kernel and tools can change underneath.

## 1. Digital Employees

A chat window forgets the job when the tab closes. A digital employee keeps a name, a scope, a data folder, and a ledger across sessions. frago seeds two employees on first start: `hr` to define new roles and `personal-assistant` for daily work.

### Resident post and swappable kernel

The post is the durable half, written as `+R`: duties, boundaries, data slots, knowledge domains, and allowed recipes. The kernel is the replaceable half, written as `~R`: the model or CLI that executes the turn. You can change the kernel without rewriting the post, its ledger, or its files.

### Ledger and handoffs

Each employee keeps a ledger of owned artifacts and unfinished work. `frago employee ledger <post>` shows it, and `frago employee sync-ledger <post>` rescans `~/.frago` to record new items. When work crosses roles, the employee finds the owner with `frago employee discover --domain <domain>`, then sends an async question with `frago employee ask` or a guarded handoff with `frago employee invoke`. Results return to the caller session, and files under `~/.frago/data` carry the context.

### Same-role clones

An execution employee can split parallel work into same-role clones. The clone starts from inside an execution employee session, inherits the post context and rules, and works in an isolated directory such as its own `git worktree`. Clones report back to the parent session when done. The cap is `depth=1`: a clone cannot start another clone, and management posts cannot start clones.

```bash
frago employee list                                   # Show active posts
frago employee discover --domain research             # Find the post that governs a domain
frago employee invoke <post> "..."                    # Hand off work across roles
frago employee ask <post> "..."                       # Ask a peer asynchronously
frago employee clone --label "auth-tests" --cwd ../wt-auth "..."  # Run inside an execution employee session (depth=1)
```

### A task from start to finish

1. You open a post from the cockpit or call it with `frago employee invoke`.
2. The post loads its scope, data slots, and rules, then hands the turn to its bound kernel.
3. The kernel works with the browser, the desktop stage, recipes, and shared files.
4. At a fork, the employee emits a decision card; otherwise it writes output under `~/.frago/data`.
5. The ledger records new artifacts, and results return to the caller session.

## 2. Swappable Kernels

A post does not depend on one vendor. Five active kernels run behind the same contract: built-in `CoreAgent`, `Claude Code`, `Codex`, `OpenCode`, and `Antigravity` (`agy`). `CoreAgent` is the default and needs no external CLI. All five support profile activation through `frago profile`.

Two global slots choose the default kernel. `main_agent_kernel` defaults to `coreagent`; `worker_agent_kernel` defaults to `follow_main`. If the selected kernel is unavailable, frago exits with code 3 and prints how to fix it. It never silently swaps to another kernel.

Each post binds its kernel at hire time with `--kernel-mode pinned|follow_main`, and `frago employee bind <id> --kernel <core>` changes the binding later. A post in `follow_main` mode tracks the global main kernel; a `pinned` post keeps the chosen kernel.

The ontology defines seven orthogonal capability facets that every kernel adapter implements: `identity_probe`, `lifecycle_action`, `transcript_sync`, `awaiting_input_probe`, `busy_probe`, `context_watermark`, and `hook_injection`. Each facet adapts at one of three levels: native, adapted, or fallback. See [Agent Cores](agent-cores.md) for the per-kernel matrix.

### Kernel slots and switching

Two global slots hold the defaults, and `frago profile default` reads or sets them.

| Slot | Default | Meaning |
|---|---|---|
| `main_agent_kernel` | `coreagent` | Kernel for interactive sessions |
| `worker_agent_kernel` | `follow_main` | Kernel for worker turns; follows the main slot |

```bash
frago profile list                            # Show saved API profiles
frago profile targets                         # Show kernels available on this machine
frago profile default                         # Read the current default kernel
frago employee bind researcher --kernel codex  # Rebind one post without editing it
```

`frago profile targets` also prints why a kernel is unavailable. Rebind a post whenever another CLI suits the task; its definition, ledger, and files stay unchanged.

## 3. Shared Context in Plain Files

Memory lives in plain local files, not inside a closed chat history. Four kinds of shared context cover different needs:

- **Data folders**: outputs land in `~/.frago/data/<subject>/<YYYYMMDD>-<slug>/`, and both levels are required. Run `frago context data:<keyword>` to find an existing home before creating one.
- **Knowledge domains**: structured notes stored per domain. Use `frago def list`, `frago <domain> find`, and `frago <domain> save --name=<doc> --data='{...}' --content='[...]'`.
- **Session memory**: `frago session list`, `frago session search`, `frago session ask`, and `frago session read`. Search scans the Claude Code, OpenCode, and Codex stores.
- **Todos**: `frago todo add`, `frago todo list`, and `frago todo done <id>`, with one JSON file per todo.

![Two crews share context through local files](images/compare-crew-context.png)

Every employee reads and writes these files directly. A handoff passes paths and session records, so the next role starts from the previous role's output.

### Shared context commands

```bash
frago context data:release-notes                          # Find an existing data folder
frago def list                                            # List knowledge domains
frago session search "launch checklist" --days 30 --top 5  # Search past sessions
frago todo add "Review the pricing page"                  # Capture a follow-up
frago employee ledger personal-assistant                  # Show an employee's ledger
frago employee sync-ledger personal-assistant             # Rescan ~/.frago for new artifacts
```

Handoffs pass paths, not hidden state. Any employee, kernel, or terminal session can pick up the same folder and continue.

## 4. Two Workspaces and Decision Cards

### Signed-in browser and virtual desktop

`frago browser` drives a signed-in browser through the extension bridge. It uses Chrome for Testing by default and falls back to an installed browser if the fetch fails. Pages live in colored tab groups; background actions do not steal focus, and `scroll --activate` brings the page forward. `frago desktop` drives a virtual desktop stage with tmux, browser, images, video, HTML slides, caption straps, voice, camera moves, and recorded play sequences. CDP ports are limited to 9222 and 9223.

### Decision cards and decision inbox

At a real fork, an employee calls `frago app ask` to emit one decision card. Four component types exist: `single-choice`, `multi-choice`, `text-answer`, and `choice-and-text`. Options use the format `KEY|short name|effect`, with at most one recommended option. For unattended or scheduled work, `frago app propose` places a non-blocking item in the decision inbox. Scheduled sessions cannot emit interactive cards.

```bash
frago app ask single-choice --question "Ship to beta?" \
  --option "A|Yes|Enable beta users today" --option "B|No|Hold for one week" --recommended A
frago app propose single-choice --question "Publish the updated pricing copy?" \
  --why "Low risk, can wait" \
  --option "A|Publish|Update public pricing copy" --option "B|Hold|Keep current draft" --recommended A
```

## 5. Zero-Token Recipes and Guardrails

### Explore once, run as code

The first run lets an employee explore with a model. Once the path works, `frago recipe plan`, `frago recipe create`, and `frago recipe validate` turn it into executable code. Later runs consume zero tokens and return the same result. Recipes run inside kernel-level path isolation (`bwrap` on Linux, `sandbox-exec` on macOS); secrets and outbound network are not isolated.

Recipe sources resolve in order: User > Community > Official. The package ships three Official Feishu recipes: `feishu_console`, `feishu_send_message`, and `feishu_stream_messages`. `frago recipe list --source` accepts `user`, `community`, or `all`.

### Rules, hooks, and LightAgent

Two layers review work in the background. Static rules live in `~/.frago/hook/builtin-rules.json` and `~/.frago/hook-rules.json`; they match events in milliseconds and are managed with `frago hook-rules`. LightAgent sends the last few turns plus rule, book, and domain indexes to a cheap model at three moments: before a prompt is submitted, at turn end, and before a veto. Its switch is `hook_review.enabled` in `~/.frago/config.json`, and `FRAGO_REVIEW=off` overrides it for one session.

### Recipe and guardrail commands

```bash
frago recipe list                          # List recipes across all sources
frago recipe list --source user            # Only your recipes (user|community|all)
frago recipe info feishu_console           # Show metadata and parameters
frago recipe run feishu_console --params '{"action":"status"}'
frago recipe plan my_report --prompt "Build a weekly summary from local files"
frago recipe create my_report
frago recipe validate ~/.frago/recipes/atomic/system/my_report
frago hook-rules list                      # Show static hook rules
```

A recipe is reviewable code under `~/.frago/recipes/`. Keep secrets out of recipe files and pass them through the secret store.

## 6. Beyond One Machine

| Capability | Command | What it does |
|---|---|---|
| Scheduled tasks | `frago schedule` | Run a recipe, prompt, or command on a cron or interval, bound to an employee |
| Vibe teaming | `frago team` | Pair two people's sessions across machines through a relay |
| Remote control | `frago remote` | Send briefs to another frago instance and read replies |
| Messaging channels | `frago channel` | Connect Feishu and other channels to an employee |
| Usage ledger | `frago usage report` | Daily token usage merged from three sources |
| Project resources | `frago workspace` | Collect skills, memories, and project files from scan roots |

### Scheduled, paired, and remote work

```bash
frago schedule add my_report --cron "0 8 * * *" --employee analyst --notify-on change
frago team open                                         # Start a pair and print the join code
frago remote add prod --url <url> --token <token>       # Save another frago instance
frago usage report                                      # Daily token usage from three sources
frago workspace collect --dry-run                       # Preview collected project resources
```

A schedule can bind an employee and notify on change. A remote sends one brief to another frago's personal assistant and waits for the reply. See [Server Deployment](server-deployment.md) for setup on a second machine.

## 7. How Frago Compares

| Adjacent idea | What it is | How frago differs |
|---|---|---|
| Skills | Methodology documents for an agent | frago runs them inside a post with a ledger and executable recipes |
| Workflow builders | Drag-and-drop node graphs | frago recipes are scripts created from an observed run; there is no diagram to maintain |
| RAG | Vector retrieval over document chunks | frago keeps plain files and structured domains that an agent reads directly |
| Multi-agent frameworks | Prompt-defined roles inside one script | frago posts persist on disk with data folders, rules, and bounded clones |

## 8. Concept Cheat Sheet

| Concept | Problem solved | Core command | Stored at |
|---|---|---|---|
| Digital employee | Keeps a long-running job | `frago employee list` | `~/.frago/employees/` |
| Resident post (+R) | Durable duties and boundaries | `frago employee hire` | `~/.frago/employees/` |
| Swappable kernel (~R) | Change model without losing the post | `frago employee bind <id> --kernel <core>` | Post config |
| Ledger | Tracks owned artifacts | `frago employee ledger <post>` | `~/.frago/` |
| Same-role clone | Parallel work with a bound | `frago employee clone` | Isolated cwd |
| Shared context | Memory across sessions | `frago context data:<keyword>` | `~/.frago/data/` |
| Knowledge domain | Reusable structured notes | `frago def list` | Domain files |
| Decision card | One clear choice at a fork | `frago app ask` | Session UI |
| Zero-token recipe | Re-run without model cost | `frago recipe run` | `~/.frago/recipes/` |
| Signed-in browser | Work in logged-in tabs | `frago browser navigate` | Browser profile |
| Scheduled task | Run work on a timer | `frago schedule add` | Schedule config |
| Vibe teaming | Pair sessions across machines | `frago team open` | Relay session |
| Virtual desktop | Scripted stage and recording | `frago desktop up` | Stage runtime |
| Usage ledger | Daily token totals | `frago usage report` | Usage records |

**Next**: [User Guide](user-guide.md) · [Agent Cores](agent-cores.md) · [Architecture North Star](architecture-north-star.md) · [Back to README](../README.md)
