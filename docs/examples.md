# frago Agent OS Playbook

[简体中文](examples.zh-CN.md) · [Back to README](../README.md)

Six plays cover the core loop of a local Agent OS: hire digital employees, hand work across posts, run parallel clones, drive a signed-in browser, freeze a repeatable recipe, and recover context across sessions and machines.

Each play follows the same shape:

- **The scene** — when to reach for it.
- **What you say** — one sentence to the cockpit or an employee session.
- **What you see** — the surfaces that change.
- **Where it lands** — the files you can open afterwards.
- **Commands** — a folded block of commands that match the current CLI.

Shared locations used by every play:

| Path | Holds |
|---|---|
| `~/.frago/data/<subject>/<YYYYMMDD>-<slug>/` | Shared context and data files |
| `~/.frago/recipes/` | User recipes and their scripts |
| `~/.frago/sessions/` | Searchable session backup across kernels |
| `~/.frago/employees/` | Employee post definitions and ledgers |

Two checks before the first play:

```bash
frago doctor
frago employee list
```

The cockpit is at `http://127.0.0.1:8093`. Run `frago doctor` first if a command fails. Deeper references live in [User Guide](user-guide.md), [Recipes](recipes.md), [Browser Support](browser-support.md), and [Server Deployment](server-deployment.md).

## Play 1: Hire with hr, Ship a Result

**Before you start.** Finish `#setup` so a model provider is configured. The cockpit opens on the Employees page.

**The scene.** A fresh install ships with `hr` and `personal-assistant`. You need a competitor analyst who files a first report today.

**What you say.** Open Employees, select `hr`, and type: "Hire a competitor analyst to track pricing on three product sites and deliver a comparison table today."

**What you see.** `hr` creates the employee card, sets the job scope, and hands the first task to the new post. The task timeline shows the plan, the files it reads, and the report draft.

**Where it lands.** `~/.frago/data/market-research/<YYYYMMDD>-competitor-pricing/`

**Try this next.** Reopen the employee tomorrow and continue from the ledger instead of re-briefing.

**Verify in the cockpit.** The Employees page shows `market-analyst` with its kernel mode and scope. The Tasks page shows the first task timeline.

<details>
<summary><b>Commands</b></summary>

```bash
# Inspect the built-in recruiter and the current posts
frago employee list
frago employee show hr

# Hire a new execution post
frago employee hire market-analyst \
  --title "Competitor Analyst" \
  --role-type execution \
  --kernel-mode follow_main \
  --description "Track pricing for three products" \
  --scope "market-research" \
  --domain market-research

# Confirm the post, then give it the first task
frago employee show market-analyst
frago employee context market-analyst
frago employee invoke market-analyst "Build a pricing comparison table for three products" --wait

# Read the ledger and locate the shared data folder
frago employee ledger market-analyst
frago employee data market-analyst
frago context data:competitor-pricing

# Ask hr to plan a recurring digest for the new post
frago employee ask hr "Draft a weekly pricing digest for market-analyst"
```

</details>

## Play 2: Run Same-Role Clones in Parallel

**Before you start.** Open an execution employee session in the cockpit. The clone command is not a standalone terminal command.

**The scene.** One developer employee owns three modules. The work splits cleanly, and each branch needs its own working directory.

**What you say.** Inside the developer employee session: "Run auth, export, and billing in parallel, each in its own working directory, and report back when done."

**What you see.** A session tree with the parent task and three clones. Each clone keeps the same role rules, works in its own `git worktree`, and reports back to the parent session.

**Where it lands.** Each worktree under `../frago-wt-*`, plus reports under `~/.frago/data/<subject>/<YYYYMMDD>-<slug>/`

**Boundary.** A clone is dispatched by an execution employee from inside its own session. The depth cap is `depth=1`: a clone cannot spawn another clone, and management posts cannot clone. A direct terminal call exits with code 3.

**Verify in the cockpit.** The Tasks page shows the parent session and three child sessions, each with its worktree path. The parent ledger collects their reports.

<details>
<summary><b>Commands</b></summary>

```bash
# Run inside an execution employee session.
# Dispatched by the execution post itself; depth=1 means a clone cannot clone again.
git worktree add ../frago-wt-auth -b feat/auth
git worktree add ../frago-wt-export -b feat/export
git worktree add ../frago-wt-billing -b feat/billing

# Three clones: two async with callbacks, one blocking
frago employee clone --label AUTH --cwd ../frago-wt-auth --async "Implement auth middleware and tests"
frago employee clone --label EXPORT --cwd ../frago-wt-export --async "Implement CSV export and tests"
frago employee clone --label BILLING --cwd ../frago-wt-billing --wait "Implement billing summary and tests"

# Longer briefs can come from a file, with an explicit timeout
frago employee clone --label EXPORT --prompt-file export-task.md \
  --cwd ../frago-wt-export --async --timeout 1800

# Check the worktrees from the parent session
git worktree list
frago employee ledger developer

# Inspect clone flags and the post record
frago employee clone --help
frago employee show developer
```

</details>

## Play 3: Hand Off with a Decision Card

**Before you start.** You need a post to hand work to, such as `market-analyst` from Play 1, and a peer post for the question.

**The scene.** Research produces a pricing table, a developer question needs a quick answer, and one source choice is yours to make.

**What you say.** To `personal-assistant`: "Have market-analyst compile the competitor pricing table, ask developer to verify the export endpoint, and hand me a decision card if we need to pick a source."

**What you see.** The timeline shows an async handoff, a peer question, and one decision card with option A, option B, and a recommended choice. Work continues after you click. In unattended sessions, the same request lands in the decision inbox instead.

**Where it lands.** `~/.frago/data/market-research/<YYYYMMDD>-competitor-pricing/`

**Why it works.** Handoffs pass file paths and session history instead of pasting context. The card records the choice, the reason, and the consequence.

**Verify in the cockpit.** The parent session shows the handoff result, the peer answer, and your card choice in order. The decision inbox keeps proposals that did not block.

<details>
<summary><b>Commands</b></summary>

```bash
# Find who owns the topic, then hand off and ask a peer
frago employee discover --domain market-research
frago employee invoke market-analyst "Turn competitor pricing into a markdown table" --async
frago employee ask developer "Is the export endpoint still available?" --wait

# Blocking decision card with two options
frago app ask single-choice \
  --question "Which source should the pricing table trust?" \
  --why "Official pages are public; channel quotes need confirmation." \
  --option "A|Official public pages|Free to verify, may lag promotions" \
  --option "B|Channel quote sheet|Accurate but needs a sales contact" \
  --recommended A

# Non-blocking proposal for unattended runs
frago app propose single-choice \
  --question "Publish the table to /app?" \
  --option "A|Publish|Visible to signed-in readers" \
  --option "B|Keep local|No page yet"

# Check both posts, then read the ledger after the handoff settles
frago employee show market-analyst
frago employee show developer
frago employee ledger market-analyst
```

</details>

## Play 4: Collect Data with Signed-In Browser

**Before you start.** Start the extension bridge once and confirm the extension is connected. The first `frago browser start` fetches Chrome for Testing if needed.

**The scene.** A pricing page needs your logged-in session. You do not want a visible window to steal focus while you work.

**What you say.** "Use my signed-in browser to capture pricing from three vendor sites, save screenshots in the research folder, and do not steal my mouse."

**What you see.** A color tab group opens and works in the background. Navigation, scrolling, and screenshots stay in that group without activating the tab. The highlight stays on the element you asked for.

**Where it lands.** `~/.frago/data/market-research/<YYYYMMDD>-competitor-pricing/`

**More surface.** For scripted stage demos with `frago desktop`, see [Browser Support](browser-support.md).

**Verify in the cockpit.** The Desktop page lists the `research` tab group with its colored label. The Files page shows the saved screenshot.

<details>
<summary><b>Commands</b></summary>

```bash
# Start the extension bridge and work in a named tab group
frago browser start
frago browser navigate https://example.com/pricing --group research
frago browser get-content --group research ".price"
frago browser screenshot --group research ~/.frago/data/market-research/pricing.png --full-page
frago browser highlight --group research ".price" --color "#FF6B6B"

# Background operations: scroll, inspect, and list tabs in the group
frago browser scroll --group research down
frago browser exec-js --group research "document.title" --return-value
frago browser list-tabs --group research
frago browser detect --group research
frago browser get-title --group research
frago browser status
frago browser groups

# Wait for dynamic prices before reading them
frago browser wait --group research 2
frago browser click --group research ".load-more"

# Authenticated proxy flags are global and go before the subcommand
frago --proxy-host 127.0.0.1 --proxy-port 7890 \
  --proxy-username "$PROXY_USER" --proxy-password "$PROXY_PASS" browser start

frago browser stop
```

</details>

## Play 5: Freeze a Zero-Token Scheduled Recipe
**The scene.** You explore a source once in a chat session. The steps settle, and the same steps should run every morning without a model call.

**What you say.** "Turn this morning price check into a scheduled recipe and notify me when prices change."

**What you see.** A validated workflow recipe in `~/.frago/recipes/workflows/daily_prices/` and a schedule entry on the Schedules page. Each run costs zero tokens and prints JSON to stdout.

**Where it lands.** `~/.frago/recipes/workflows/daily_prices/` and run history under `~/.frago/recipes/`

<details>
<summary><b>Commands and a compliant workflow</b></summary>

```bash
frago recipe plan daily_prices --prompt "Compare daily pricing updates and post a summary via feishu_send_message" --type workflow --runtime python && frago recipe create daily_prices
frago recipe validate ~/.frago/recipes/workflows/daily_prices
printf '%s' "$REPORT_TOKEN" | frago recipe set-secret REPORT_TOKEN --recipe daily_prices
frago schedule add daily_prices --cron "0 8 * * *" --notify-on change --notify-to desktop
```

```yaml
# recipe.md
---
name: daily_prices
type: workflow
runtime: python
description: "Compile pricing updates and send a summary through feishu_send_message"
use_cases: ["Daily price tracking"]
output_targets: ["stdout"]
dependencies: ["feishu_send_message"]
uses_frago_cli: true
secrets:
  REPORT_TOKEN: {type: string, required: true}
flow:
  - step: 1
    action: "notify_summary"
    description: "Send the price digest through the bundled Feishu recipe"
    recipe: "feishu_send_message"
version: "1.0.0"
---
```

```python
# frago-recipe/1
# Generated by `frago recipe create`. Built on the `Recipe` base class.
import json, os, subprocess
from frago_recipe import Recipe

class DailyPrices(Recipe):
    name = "daily_prices"
    version = "1.0.0"
    default_mode = "run"

    def mode_run(self) -> dict:
        secrets = json.loads(os.environ.get("FRAGO_SECRETS", "{}"))
        payload = {"chat_id": self.params.get("chat_id", ""), "text": "Daily prices checked"}
        p = subprocess.run(["frago", "recipe", "run", "feishu_send_message", "--params", json.dumps(payload)], capture_output=True, text=True)
        if p.returncode != 0:
            raise RuntimeError(p.stderr.strip())
        return {"sent": True, "has_token": bool(secrets.get("REPORT_TOKEN"))}

DailyPrices.main()
```
</details>

## Play 6: Recover Memory and Pair Remotely

**Before you start.** Have a second machine with frago running, or use an SSH tunnel to reach one. Session search reads the local backup.

**The scene.** You remember solving a browser problem last month, and now a second machine should share context and take remote briefs.

**What you say.** "Find how we fixed the browser extension bridge last month and save the takeaway to a knowledge domain; pair this machine with the remote box and have it run weekly_report."

**What you see.** `session search` scans transcripts from `claude`, `opencode`, and `codex`. `session ask` extracts the answer from one session. A domain entry stores the conclusion, and the Pairs page shows the live link. Remote briefs arrive on the other machine and reply in the current session.

**Where it lands.** `~/.frago/sessions/` for session memory, `~/.frago/def/` for knowledge domains, and the current session for remote replies.

**Why it works.** Session history stays in plain files, so any kernel's past work remains searchable after switching kernels.

<details>
<summary><b>Commands</b></summary>

```bash
# Search and question past sessions across claude, opencode, and codex
frago session search "how we fixed the browser extension bridge" --terms "extension,EXTENSION_NOT_READY" --days 60 --top 5
frago session read <session-id>
frago session ask <session-id> "Root cause and final fix?" --tail 30

# Store the conclusion in a reusable knowledge domain
frago def list
frago def add browser-notes --purpose "Browser troubleshooting notes" \
  --schema '{"fields":[{"name":"topic","type":"string"},{"name":"status","type":"string"}]}'
frago browser-notes save --name extension-bridge --data '{"topic":"extension bridge","status":"resolved"}' \
  --content '["Wait for EXTENSION_NOT_READY to clear before navigating"]'
frago browser-notes find -- --name=extension-bridge

# Pair two machines and read shared messages
frago team open
frago team join --team-code <team-code>
frago team status --team-code <team-code>
frago team read --team-code <team-code>
frago team send --team-code <team-code> "Auth module is ready for review"
frago team verify --team-code <team-code>

# Remote control over an SSH tunnel
ssh -L 18093:127.0.0.1:8093 box
frago remote add box --url http://127.0.0.1:18093 --token <token>
frago team list
frago remote list
frago remote status box
frago remote send box "Run weekly_report and publish the output to /app/weekly_report"
frago remote chat box
```

</details>
