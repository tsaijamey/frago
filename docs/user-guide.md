# User Guide

English · [简体中文](user-guide.zh-CN.md) · [Back to README](../README.md)

This guide starts from the cockpit and moves to daily work. The first five minutes use only the browser UI. Commands appear later for repeatable tasks, with links to the deep-dive pages.

## Your First 5 Minutes

No terminal is needed for the first win. After the installer starts the service and opens `http://127.0.0.1:8093`, complete three steps.

### Step 1: Open the Cockpit and Finish Setup

1. Open `http://127.0.0.1:8093` in your browser. The installer opens it for you.
2. On first launch the `#setup` wizard asks for language, model provider, and API key. Click the read-only connectivity test and confirm it passes. Turn hook review on or off as you prefer.
3. Finish the wizard and enter the cockpit.

`#setup` covers language, model provider and key, connectivity testing, and hook review. For Feishu channels, Chrome for Testing pre-download, or autostart, see [Installation](installation.md).

### Step 2: Delegate One Small Job

1. Open **Employees** in the sidebar.
2. Click `personal-assistant` or `hr`. A new session opens with that role's context.
3. Describe one small task in plain language, for example "Turn this week's loose notes into a prioritized list and save it as a file."
4. Watch the task timeline. If a choice is yours to make, the employee emits one decision card. Pick an option and the job continues.

### Step 3: Find the Output in Data

Open **Data** in the sidebar and find the new folder. Outputs land under `~/.frago/data/<subject>/<YYYYMMDD>-<slug>/`. Preview files in the cockpit, or open the folder from **Files**.

You have finished the first loop when you see one task timeline, at most one decision card, and one saved file under `~/.frago/data/`.

## Inside the Cockpit

### The Ten Sidebar Items

| Item | What it shows | Common action |
|---|---|---|
| Tasks | Sessions, timelines, clone trees | Start or inspect an agent task |
| Desktop | Virtual desktop stage | Watch or record a stage run |
| Pairs | Paired sessions | Read another session beside yours |
| Employees | Digital employee posts | Open a session or manage a role |
| Recipes | Local, community, and official recipes | Browse, inspect, run |
| Todos | Local todo list | Capture follow-up items |
| Schedules | Timed recipe, prompt, and command runs | Enable, run, inspect history |
| Data | `~/.frago/data` folders and artifacts | Read or locate outputs |
| Files | Local file tree | Browse project files |
| Settings | AI providers, Harness tools, sidecar, resources, appearance | Configure keys and kernels |

### Decision Cards and the Decision Inbox

A decision card pauses a live session until you choose. Four shapes exist: single choice, multiple choice, free text, or choice plus text. Each option has a short key, a name, and the effect of picking it. The employee may mark one option as recommended.

A decision inbox item is non-blocking. Use it for unattended or scheduled work, where interactive cards are disabled. The cockpit lists open items for later review.

## Working with Digital Employees

### Two Built-in Employees

`hr` defines new roles and `personal-assistant` handles daily coordination. Both appear on first start and open from the Employees page. Run `frago employee list` to see posts from a terminal.

### Hire and Bind

Ask `hr` to design a post, or create one from the terminal:

```bash
frago employee hire researcher \
  --title "Researcher" --role-type execution --kernel-mode follow_main \
  --description "Collect and summarize sources" --scope "Read-only research"
```

Each post binds an execution kernel. Change the kernel without touching the post definition:

```bash
frago employee bind researcher --kernel codex   # Switch this post to Codex
```

`--kernel-mode` is chosen at hire time. `follow_main` tracks the global main kernel; `pinned` keeps the chosen kernel. For the full kernel list and adaptation matrix, see [Agent Cores](agent-cores.md).

### Hand Off Across Roles

```bash
frago employee discover --domain research            # Find the post that governs a domain
frago employee invoke writer "Draft release notes"   # Guarded cross-role handoff
frago employee ask researcher "Confirm this figure"  # Async peer question
```

Inside an interactive session, `invoke` and `ask` return asynchronously and post results back to the caller. Add `--wait` to block for the answer. Shared files under `~/.frago/data` and session history carry the context.

### Run Same-Role Clones

An execution employee can split parallel work into same-role clones from inside its own session. Clones inherit the role context and rules, work in isolated directories, and report back when finished. The cap is `depth=1`: a clone cannot spawn another clone, and management posts cannot clone.

```bash
frago employee clone --label "tests-a" --cwd ../wt-a "Add API tests"  # Run inside an execution employee session (depth=1)
frago employee clone --label "tests-b" --async "Add UI tests"         # Non-blocking clone with callback
```

## Daily Capabilities

### Signed-In Browser

`frago browser` uses the extension bridge by default and drives your signed-in Chrome for Testing profile. Pages open in colored tab groups, and background scrolling does not steal focus. If the extension is not ready, run `frago browser start`; error `-32003` is the cue. For every flag and visual tool, see [Browser Support](browser-support.md).

```bash
frago browser start                                      # Launch the extension bridge browser
frago browser navigate https://example.com --group work  # Open or replace the group tab
frago browser screenshot ~/.frago/data/research/20261217-page/page.png --group work
```

### Virtual Desktop

`frago desktop` runs a scriptable stage with a tmux terminal, browser window, images, video, slides, caption straps, and voice. Use it for demos and recordings without taking over your desktop.

```bash
frago desktop status      # Check whether the stage is running
frago desktop up          # Bring the stage up
frago desktop play '["rec start --name demo", "browser open https://example.com", "rec stop"]'
```

Detailed stage commands live in `frago book desktop-usage` and [Browser Support](browser-support.md).

### Zero-Token Recipes

Recipes turn a working exploration into code that runs without a model. The package ships three Official Feishu recipes: `feishu_console`, `feishu_send_message`, and `feishu_stream_messages`. Lookup order is User > Community > Official.

```bash
frago recipe list                          # List recipes from all sources
frago recipe list --source user            # Only your recipes (user|community|all)
frago recipe info feishu_console           # Show metadata and parameters
frago recipe run feishu_console --params '{"action":"status"}'
```

Create or revise a recipe:

```bash
frago recipe plan my_report --prompt "Build a weekly summary from local files"
frago recipe create my_report
frago recipe validate ~/.frago/recipes/atomic/system/my_report
```

Recipes run in kernel-level path isolation (`bwrap` or `sandbox-exec`). Secrets and outbound network are not isolated. Full workflow syntax and secrets handling are in [Recipes](recipes.md).

### Schedules

Schedules run a recipe, a natural-language prompt, or a shell command on an interval or cron expression.

```bash
frago schedule add my_report --cron "0 8 * * *" --employee analyst --notify-on change
frago schedule list          # List all schedules
frago schedule run <id>      # Trigger once without changing the cadence
frago schedule history <id>  # Inspect past runs
```

### Memory, Data, and Knowledge

Four places hold memory across sessions:

- Data folders: `~/.frago/data/<subject>/<YYYYMMDD>-<slug>/`; find existing homes with `frago context data:<keyword>`.
- Knowledge domains: `frago def list`, `frago <domain> find`, and `frago <domain> save`.
- Session memory: `frago session list`, `frago session search`, and `frago session ask`.
- Todos: `frago todo list`, `frago todo add`, and `frago todo done <id>`.

`frago session list --agent-type` accepts `claude|opencode|codex|coreagent|agy|all`. `session search` scans the Claude Code, OpenCode, and Codex stores.

```bash
frago context data:weekly-report
frago session list --agent-type claude
frago session search "pricing table decision" --days 30 --top 5
```

### Vibe Teaming and Remote Control

Vibe teaming pairs two people's sessions across machines. Remote control sends briefs to another frago instance, such as a server deployment.

```bash
frago team open                         # Start a pair and print the join code
frago team join --team-code <code>      # Join from the other machine
frago team send --team-code <code> "Check the staging logs"
frago remote add prod --url <url> --token <token>
frago remote send prod "Run the nightly report"
```

### Usage and Project Resources

`frago usage report` merges daily token counts from three sources. `frago workspace` gathers skills, memories, and project files from your scan roots into `~/.frago/workspaces/`.

```bash
frago usage report                        # Daily token usage
frago workspace set-scan-roots ~/repos/   # Choose directories to scan
frago workspace list                      # List discovered projects
frago workspace collect --dry-run         # Preview what would be collected
```

## Command Cheat Sheet by Task

| Task | Commands | Details |
|---|---|---|
| Daily start | `frago start`, `frago server status`, `frago doctor` | [Installation](installation.md) |
| Employees | `frago employee list/show/hire/bind/invoke/ask/clone` | [Agent Cores](agent-cores.md) |
| Browser | `frago browser start/navigate/screenshot/stop` | [Browser Support](browser-support.md) |
| Desktop | `frago desktop status/up/play/slide/strap/say` | [Browser Support](browser-support.md) |
| Recipes | `frago recipe list/info/run/plan/create/validate` | [Recipes](recipes.md) |
| Schedules | `frago schedule add/list/toggle/run/history/remove` | This page |
| Memory | `frago context data:`, `frago def list`, `frago session search/ask` | [Concepts](concepts.md) |
| Pairing | `frago team open/join/read/send/verify`, `frago remote add/send/chat` | [Server Deployment](server-deployment.md) |
| Scenarios | End-to-end plays | [Examples](examples.md) |
| Usage and workspace | `frago usage report`, `frago workspace collect` | This page |
| Health check | `frago doctor`, `frago doctor --json` | This page |

## Troubleshooting

### Run Doctor First

```bash
frago doctor           # Check uv, Python, CoreAgent, profiles, port 8093, browser, autostart
frago doctor --json    # Machine-readable output for scripts
```

Start every investigation with `frago doctor`. It reports which check failed and the command that fixes it.

### Common Fixes

| Problem | Fix |
|---|---|
| Port 8093 busy | Run `frago server status`, then `frago server stop` and `frago start` |
| Model provider missing | Open `#setup` or **Settings → AI Providers**, enter the key, run the connectivity test |
| Browser bridge not ready | Run `frago browser start`; check for error `-32003` |
| Recipe not found | Run `frago recipe list` and `frago recipe list --source all`; check the name spelling |
| Output missing in Data | Confirm `~/.frago/data/<subject>/<YYYYMMDD>-<slug>/` exists; refresh **Data** |
| Scheduled run missed | Run `frago schedule history <id>` and `frago schedule list`; check the toggle state |
| Kernel missing | Run `frago profile targets`; a missing default kernel exits with code 3 |
| Usage report is empty | Run `frago usage report --day <YYYY-MM-DD>` and check the three source stores |
| Workspace resources missing | Run `frago workspace list`; set scan roots with `frago workspace set-scan-roots` |

## Next Steps

- Understand the model: [Concepts](concepts.md)
- Compare kernels: [Agent Cores](agent-cores.md)
- Follow end-to-end plays: [Examples](examples.md)
- Run on a server: [Server Deployment](server-deployment.md)
- Back to [README](../README.md)
