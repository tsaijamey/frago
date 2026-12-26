<div align="center">

<img src="https://raw.githubusercontent.com/tsaijamey/frago/main/docs/images/logo.png" width="72" alt="frago" />

# frago

**The Agent OS that runs on your computer, with a resident team of digital employees.**

frago gives AI agents a computer to work on. Hire digital employees (researcher, developer, assistant), each with a role, a rulebook, and its own data folder. They keep a ledger, hand work to each other without copy-paste, and drive your signed-in browser and a background desktop. When a call is yours to make, they stop and hand you one card.

**Open source (MIT) · macOS, Windows, Linux · Runs out of the box with the built-in CoreAgent · No CLI agent required**

English · [简体中文](https://github.com/tsaijamey/frago/blob/main/README.zh-CN.md) · [**Install in 30 seconds**](#install-in-30-seconds) · [Core Concepts](https://github.com/tsaijamey/frago/blob/main/docs/concepts.md) · [Documentation](#documentation-and-community) · [frago.ai](https://www.frago.ai) · [Discussions](https://github.com/tsaijamey/frago/discussions)

<img src="https://raw.githubusercontent.com/tsaijamey/frago/main/docs/images/compare-crew-context.png" width="880" alt="Left: copy-pasting between isolated chat windows; right: digital employees managing structured local data and session history, where one employee's output becomes the next employee's context" />

</div>

---

## Install in 30 Seconds

**macOS / Linux**
```bash
curl -fsSL https://frago.ai/install.sh | sh
```

**Windows (PowerShell)**
```powershell
irm https://frago.ai/install.ps1 | iex
```

The installer does not check for Node.js and does not require an existing CLI agent. After it finishes:

1. The `frago` CLI, the built-in `CoreAgent`, and the local service are installed.
2. The service starts and opens the cockpit at `http://127.0.0.1:8093`.
3. The first-run wizard at `#setup` sets language, model provider and API key, runs a read-only connectivity test, and reviews hooks.

Feishu channel setup, Chrome for Testing download, and autostart are optional and run on demand with `frago init` or `frago autostart enable`.

Pass `--cn` for a China mirror, `--official` for PyPI, or `--no-start` to skip launching the service.

<details>
<summary>Manual install and Claude Code plugin (2 options)</summary>

**Manual install** (requires Python 3.13+):
```bash
uv tool install frago-cli   # Install the CLI and Web cockpit
frago init                  # Check dependencies and initialize config
frago server start          # Start the service at http://127.0.0.1:8093
```

**Claude Code plugin**: run these two commands inside Claude Code, then tell the agent "Install frago for me".
```text
/plugin marketplace add tsaijamey/how-to-install-frago
/plugin install how-to-install-frago@how-to-install-frago
```
See the [installation guide](https://github.com/tsaijamey/frago/blob/main/docs/installation.md) and [how-to-install-frago](https://github.com/tsaijamey/how-to-install-frago) for platform details.

</details>

---

## What a Chat Window Can't Do

Ordinary tools leave part of the control plane outside your hands. This table shows what each approach owns and what frago adds.

| What people use today | Who owns the control plane | What frago Agent OS adds |
|---|---|---|
| **Single chat window** | The vendor's cloud thread | Roles, ledger, local files, browser and desktop that persist outside one thread |
| **Multi-agent script framework** | Your script and prompt glue | Durable posts, shared data folders, rules and hooks between turns |
| **Drag-and-drop orchestrator** | A fixed node graph drawn up front | Agents that explore the local environment and freeze what works into a recipe |
| **Bare CLI agent** | One terminal session at a time | Resident employees, browser tabs, background desktop, schedules and handoff |

frago owns the control plane on your machine: roles, memory, workspaces, rules, and the decision loop.

---

## Digital Employees

frago gives each role a durable place to work: a definition, a data folder, a ledger, and a set of rules that outlive any one model. Each employee has a stable name, a dedicated data folder, and a ledger that records what it owns.

### Two employees from the start

A fresh install comes with `hr` and `personal-assistant`. Ask `hr` to define a new role, such as researcher, developer, designer, or analyst, and hire it. Every employee keeps its own ledger (`frago employee ledger <id>`) and data folder, so work continues across days without re-briefing.

New roles become posts with a defined scope, so a later session starts with the same boundaries.

### Swap the engine, keep the job

A post defines duties, data folder, knowledge domains, and recipes. The kernel is a binding you can change at any time. Built-in `CoreAgent` runs directly on your own API key and does not lock you to a vendor.

The same post can also bind `Claude Code`, `Codex`, `OpenCode`, or `Antigravity` (`agy`). If the configured default kernel is unavailable, frago exits with code `3` instead of silently switching.

`frago profile default` shows or sets the default kernel. `frago employee bind <id> --kernel <core>` binds one employee to a different kernel without touching its post.

### Hand off work, or run it in parallel

Employees hand work across roles with `frago employee invoke` or ask a peer with `frago employee ask`; the reply returns to the caller session. An execution-role employee can also run several isolated same-role clones at once, for example one `git worktree` each. Copies inherit the role's rules and report back when done, and copies cannot spawn their own copies (`depth=1`), so the count stays bounded.

The ledger (`frago employee ledger <id>`) shows what an employee owns; `frago employee sync-ledger <id>` scans `~/.frago` and records new resources.

```bash
frago employee list                                    # List resident employees on this machine
frago employee invoke dev "Implement OAuth callback"   # Hand work to another role under its guardrails
frago employee ask pm "Confirm API error contract"     # Ask a peer asynchronously; the answer returns here
frago employee clone --label "auth-tests" --cwd ../wt-auth "Write OAuth tests"  # Run inside an execution-role employee session; depth=1
```

---

## The Rest of the System

Four subsystems sit behind the employees. Each is one command away and documented in its own guide.

| Area | What it does | Commands |
|---|---|---|
| **Shared local files and guardrails** | Artifacts, knowledge, memory, and todos in `~/.frago/data`; rules, hooks, and `LightAgent` review. | `frago def`, `frago session`, `frago todo` |
| **Signed-in browser and background desktop** | Color-coded tab groups in your signed-in browser; a scriptable background desktop stage. | `frago browser`, `frago desktop` |
| **Decision cards and zero-token recipes** | One card when a call is yours; deterministic code for repeat runs. | `frago app ask`, `frago recipe` |
| **Schedules, teaming, and remote control** | Timed runs, cross-machine pairing, and briefs sent to a remote frago. | `frago schedule`, `frago team`, `frago remote` |

All four are controlled from the cockpit or the CLI.

---

## Your First Two Minutes

1. Open `http://127.0.0.1:8093`. The `#setup` wizard sets your language, model provider, API key, and checks connectivity and hooks.
2. Use the sidebar: **Tasks / Desktop / Pairs / Employees / Recipes / Todos / Schedules / Data / Files / Settings**. Open **Employees** and ask `hr` for your first role, or start with `personal-assistant`.
3. Send one task. When a business call is needed, a decision card appears in **Tasks**; pick an option and the employee continues.

The whole loop runs in the browser; no terminal command is required.

---

## Documentation and Community

Every secondary topic has one entry point. Pick the row that matches your question.

| Topic | Start here |
|---|---|
| Install and upgrade | [Installation](https://github.com/tsaijamey/frago/blob/main/docs/installation.md) |
| Daily use and the cockpit | [User Guide](https://github.com/tsaijamey/frago/blob/main/docs/user-guide.md) |
| Core model and vocabulary | [Concepts](https://github.com/tsaijamey/frago/blob/main/docs/concepts.md) |
| End-to-end scenarios | [Examples](https://github.com/tsaijamey/frago/blob/main/docs/examples.md) |
| Kernels and selection | [Agent Cores](https://github.com/tsaijamey/frago/blob/main/docs/agent-cores.md) |
| Browser tabs and virtual desktop | [Browser Support](https://github.com/tsaijamey/frago/blob/main/docs/browser-support.md) |
| Zero-token recipes | [Recipes](https://github.com/tsaijamey/frago/blob/main/docs/recipes.md) |
| Cloud and server setup | [Server Deployment](https://github.com/tsaijamey/frago/blob/main/docs/server-deployment.md) |
| Source map and local dev | [Developer Docs](https://github.com/tsaijamey/frago/blob/main/docs/developer.md) |
| Architecture and layering | [Architecture North Star](https://github.com/tsaijamey/frago/blob/main/docs/architecture-north-star.md) |
| Design principles | [Design Principles](https://github.com/tsaijamey/frago/blob/main/DESIGN_PRINCIPLE.md) |
| Contributing and conduct | [Contributing](https://github.com/tsaijamey/frago/blob/main/CONTRIBUTING.md) · [Code of Conduct](https://github.com/tsaijamey/frago/blob/main/CODE_OF_CONDUCT.md) |

Community: [Community Recipes](https://github.com/tsaijamey/frago-recipe-community) · [Discussions](https://github.com/tsaijamey/frago/discussions) · [Issues](https://github.com/tsaijamey/frago/issues)

---

## Contributors

Thanks to everyone who has contributed to frago.

<a href="https://github.com/tsaijamey/frago/graphs/contributors">
  <img src="https://contrib.rocks/image?repo=tsaijamey/frago" alt="frago contributors" />
</a>

<div align="center">
<sub>MIT License · Your digital employees and local data belong to you<br/>Note: frago is an independent open-source project and is not affiliated with OpenClaw.</sub>
</div>
