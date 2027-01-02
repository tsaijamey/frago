[简体中文](recipes.zh-CN.md) · [README](../README.md)

# Recipes: Zero-Token Deterministic Assets

**Explore once with an agent. Run a thousand times with zero tokens.**

A recipe turns a workflow you explored once into a deterministic asset. The agent reads a page, finds the right selectors, fixes the parameters, and writes down the steps. From then on, `frago recipe run` repeats the work without a model call.

What a recipe gives you:

- **Deterministic output.** The same inputs produce the same result, with no model drift between runs.
- **Zero token cost.** Routine runs call local code, not a language model.
- **Readable files.** Every recipe is a `recipe.md` plus a script under `~/.frago/recipes/`.

## Four Core Capabilities

### Deterministic Execution

A recipe run has a fixed contract. stdout carries pure data only. stderr carries progress, warnings, and a one-line summary. On failure, stdout stays empty, the exit code is non-zero, and stderr ends with a single `Error:` line. Read the full log with `frago recipe executions --format json`.

```bash
# Run a recipe with JSON parameters
frago recipe run feishu_send_message --params '{"chat_id": "oc_xxx", "text": "hello"}'

# Read the full log of an execution
frago recipe executions --format json
```

Modern Python recipes inherit the `Recipe` base class from `frago_recipe`. Each `mode_*` method returns one object, and `Recipe.main()` wraps it into the standard result message. The base class provides `self.params`, `self.data_dir`, `self.store`, `self.fail`, `self.require`, `self.publish`, `self.open_page`, `self.ask`, `self.ask_frago`, and `self.ask_ai`.

### Interactive Pages and Expose

A recipe can ship a web page at `/app/<recipe>/`. Put `index.html`, `app.js`, and `app.css` under the recipe's `assets/` directory. The recipe calls `self.publish(state)` or `frago recipe publish <name>` to publish what the page shows; the page address never changes.

```bash
# Publish page state from stdin and print the page URL
echo '{"rows": 3}' | frago recipe publish my_board

# Publish state from a file to a named slot
frago recipe publish my_board --slot weekly --state-file state.json

# Open a recipe page in the WebUI
frago recipe open my_board

# Inspect or revoke an exposure
frago recipe exposed
frago recipe unexpose my_board
```

`publish` accepts state on stdin or through `--state-file`, and stores it under `~/.frago/app-state/<recipe>/<slot>.json`. `frago recipe open <name|url> [--slot <name>]` opens the page for a person inside the WebUI. A local page works without `expose`.

Page access has three levels, set on the method itself:

| Mark | Who can call it | Allowed work |
|---|---|---|
| `@export` | Other recipes through the bus, and the recipe's own page | Read-only |
| `@action` | Only the recipe's own page | Writes allowed |
| No mark | Owner only | Writes allowed |

`@action` is a permission, not a button style. Anyone who can open the page can trigger it on the owner's machine with the owner's credentials. Never mark a mode `@action` when it spends money or acts outward as the owner. A mode marked `@action` must read `self.store` or `self.data_dir`, or `validate` fails.

`frago recipe expose` is for a multi-account server that serves pages to external readers. It sets two independent axes:

- **Who can open the page:** `--public`, `--signed-in`, or `--allow <account>` (repeatable).
- **Whose data they see:** `--each-their-own` (default) gives each signed-in reader a separate slot and directory. `--shared` lets the named readers see the recipe's own slot, read-only.

```bash
# Open a page to any signed-in account, one data slot per reader
frago recipe expose my_board --signed-in

# Share one read-only result with two named accounts
frago recipe expose my_board --allow a@example.com --allow b@example.com --shared
```

`--runnable` is retired and fails with an explanation. Whether a page has buttons follows the recipe's `@action` marks on every machine. Changing an existing exposure with `--allow`, `--deny`, or `--only` edits only the named accounts.

### OS File Sandbox and Shared Data

Recipe scripts run inside a kernel-level file sandbox. Linux uses `bwrap`; macOS uses `sandbox-exec`. The default mode is `enforce`, and Windows warns and passes through. A script can write only its run landing directory and `~/.frago/recipe-data/<recipe>/`. Everything else in the home directory is outside the view.

A recipe cannot `import frago` inside the sandbox. Only the `frago_recipe` base class is on `PYTHONPATH`. Call another recipe through its CLI command and declare the dependency:

```python
import subprocess

completed = subprocess.run(
    ["frago", "recipe", "run", "feishu_send_message", "--params", payload],
    capture_output=True,
    text=True,
    timeout=120,
)
```

A script that calls `frago` must declare `uses_frago_cli: true` in `recipe.md`. `validate` rejects the recipe when the declaration is missing. `self.ask_frago([...])` is the other route for calling frago commands; the bus returns `code`, `stdout`, and `stderr`.

Scripts that call external commands such as `gh` or `ffmpeg` declare names only:

```yaml
uses_commands: [gh, ffmpeg]
```

On the first run on each machine, CoreAgent audits the command: where it is installed, which directories it reads, and whether the recipe may read them. The result is stored in `~/.frago/recipe-data/<recipe>/grants.json`, which the recipe can read but cannot edit. Later runs reuse the grant. Editing the recipe code triggers a new audit. A resident server start does not audit; run `frago recipe run` once by hand on a new machine.

Recipes share read-only data through two declarations. The producer writes `shares: share/common` to expose one subpath. The consumer writes `reads_common: [producer_name]` to read it. `frago recipe reads` lists both sides and reports missing declarations.

```yaml
# Producer
shares: share/common

# Consumer
reads_common:
  - producer_name
```

`validate` fails when a `reads_common` entry names a recipe that does not exist on this machine or does not declare `shares`. `self.common_dir` is read-only; `self.seed_dir` is copied once and then owned by the consumer. A recipe's folder on the WebUI grid is stored in `~/.frago/recipes/folders.json`, never in `recipe.md`.

### Secrets and Credentials

Declare credentials in the `secrets:` block of `recipe.md`. Values live in `~/.frago/recipes.local.json` with mode `0600`. The runner filters them by the schema and injects them as a JSON object in the `FRAGO_SECRETS` environment variable.

```python
import json
import os

secrets = json.loads(os.environ.get("FRAGO_SECRETS", "{}"))
api_key = secrets.get("digest_api_key", "")
```

Write a secret through stdin only. Command-line arguments leak into shell history and process lists, so `set-secret` rejects a terminal stdin with an error:

```bash
# Safe write through stdin
printf '%s' "$TOKEN" | frago recipe set-secret digest_api_key --recipe daily_digest

# Equivalent group form
printf '%s' "$TOKEN" | frago recipe secret set digest_api_key --recipe daily_digest
```

`secrets:` supports several credential slots for one recipe. Pass `secret_profile` in params or in a channel setting; the runner reads the key `<recipe>:<profile>` from `recipes.local.json`. The bundled Feishu recipes use this to serve several bots from one recipe.

A recipe that declares `secrets:` must reference `FRAGO_SECRETS` in its script, or `validate` fails. Reading `*_API_KEY`, `*_TOKEN`, `*_SECRET`, or `*_PASSWORD` from `os.environ` is also an error. Store only non-secret configuration in `.env` files.

## Recipe File Layout

Every recipe lives in one directory with a fixed name.

```text
~/.frago/recipes/
├── atomic/
│   ├── system/            # Single-purpose recipes and browser recipes
│   └── chrome/            # Browser-driven atomic recipes
├── workflows/             # Multi-step recipes with a flow block
└── folders.json           # WebUI folder membership

~/.frago/recipes.local.json   # Secret values, mode 0600
```

Inside one recipe directory:

```text
daily_digest/
├── recipe.md              # Metadata, inputs, outputs, flow
├── recipe.py              # Business logic for runtime: python
└── assets/                # Optional page files: index.html, app.js, app.css
```

Recipe data lives outside the recipe directory, under `~/.frago/recipe-data/<recipe>/`. The data directory is writable inside the sandbox. A recipe may read its own directory and its data directory; everything else in the home directory stays outside the view.

## Two-Minute Quick Start

Run a bundled recipe first. Three official Feishu recipes ship with frago: `feishu_console`, `feishu_send_message`, and `feishu_stream_messages`.

```bash
# List recipes from every source
frago recipe list

# Inspect the bundled sender
frago recipe info feishu_send_message

# Run it with parameters
frago recipe run feishu_send_message --params '{"chat_id": "oc_xxx", "text": "hello"}'
```

Build your own recipe with the standard four-step flow:

```bash
# 1. Write a specification (agent callers run this in the background)
frago recipe plan daily_digest --prompt "Send a short digest to a Feishu chat"

# 2. Generate the template from the specification
frago recipe create daily_digest

# 3. Fill in the business logic, then validate
frago recipe validate ~/.frago/recipes/workflows/daily_digest

# 4. Run it
frago recipe run daily_digest --params '{"chat_id": "oc_xxx", "material": "today"}'
```

`plan` and `create` block while a worker writes the files. Agent callers must start them in the background. The `--prompt` form of `create` still writes a specification first; it does not skip the spec.

### Example: A Modern Workflow Recipe

This example passes `frago recipe validate` on v1.5.154. It declares a workflow with `flow:`, calls the bundled `feishu_send_message` recipe through `subprocess`, sets `uses_frago_cli: true`, and reads a declared secret from `FRAGO_SECRETS`.

`~/.frago/recipes/workflows/daily_digest/recipe.md`:

```yaml
---
name: daily_digest
type: workflow
runtime: python
version: "1.0.0"
description: "Send a short digest message through feishu_send_message"
title:
  zh-CN: "每日摘要"
  en: "Daily Digest"
use_cases:
  - "Send a short digest to a Feishu chat on a schedule"
output_targets:
  - stdout
inputs:
  chat_id:
    type: string
    required: true
    description: "Target Feishu chat_id"
  material:
    type: string
    required: true
    description: "Text to summarize and send"
outputs:
  message_id:
    type: string
    description: "Message ID returned by feishu_send_message"
dependencies:
  - feishu_send_message
secrets:
  digest_api_key:
    type: string
    required: true
    description: "API key used by the digest script"
uses_frago_cli: true
flow:
  - step: 1
    action: "validate_input"
    description: "Check that chat_id and material are present"
    inputs:
      - source: "params.chat_id"
      - source: "params.material"
  - step: 2
    action: "send_digest"
    description: "Call feishu_send_message with the composed digest"
    recipe: "feishu_send_message"
    inputs:
      - source: "params.chat_id"
      - source: "params.material"
    outputs:
      - name: "message_id"
        type: "string"
---
```

`~/.frago/recipes/workflows/daily_digest/recipe.py`:

```python
# frago-recipe/1
# Generated by `frago recipe create`. Built on the `Recipe` base class:
# data paths, messaging, sub-recipe calls, and page publishing all go through the base class. Spec: `frago book recipe-creation`.
from __future__ import annotations

import json
import os
import subprocess

from frago_recipe import Recipe


class DailyDigest(Recipe):
    name = "daily_digest"
    version = "1.0.0"
    default_mode = "run"

    def mode_run(self) -> dict:
        self.require("chat_id", "material")
        secrets = json.loads(os.environ.get("FRAGO_SECRETS", "{}"))
        api_key = secrets.get("digest_api_key", "")
        if not api_key:
            raise self.fail("digest_api_key is missing from FRAGO_SECRETS")
        digest = f"[daily digest] {self.params['material']}"
        payload = json.dumps({
            "chat_id": self.params["chat_id"],
            "text": digest,
        })
        completed = subprocess.run(
            ["frago", "recipe", "run", "feishu_send_message", "--params", payload],
            capture_output=True,
            text=True,
            timeout=120,
        )
        if completed.returncode != 0:
            raise self.fail(completed.stderr.strip() or "feishu_send_message failed")
        result = json.loads(completed.stdout)
        return {"message_id": result.get("message_id", "")}


DailyDigest.main()
```

The `# frago-recipe/1` header stays in the first twelve lines. `validate` reads it, then checks that the class inherits `Recipe`, that `name` matches the directory, that at least one `mode_*` method exists, and that `<Class>.main()` appears at the bottom of the file.

## Three-Tier Lookup and Validation

Recipes resolve in a fixed source order:

| Priority | Source | Location | Contents |
|---|---|---|---|
| 1 | User | `~/.frago/recipes/` | Recipes you create or install locally |
| 2 | Community | `~/.frago/community-recipes/` | Recipes installed from the community repository |
| 3 | Official | `src/frago/resources/recipes/` | Bundled `feishu_console`, `feishu_send_message`, `feishu_stream_messages` |

When two sources hold the same name, the higher-priority source wins. `frago recipe list --source` accepts `user`, `community`, or `all`. The default `all` includes Official recipes. There is no `official` value for `--source`. The `info`, `run`, `schedule`, and `uninstall` commands accept only `user` or `community`.

### What Validate Checks

| Check | Failure condition |
|---|---|
| Frontmatter | YAML cannot be parsed or a required field is missing |
| Name and version | `name` has invalid characters; `version` is not `1.0` or `1.0.0` |
| Script file | The script for the declared runtime does not exist or has a syntax error |
| Dependencies | A workflow dependency is not registered on this machine |
| Flow | A workflow lacks `flow`, or a step lacks `step`, `action`, or `description` |
| Secrets | A hardcoded credential read appears, or `secrets:` is declared without `FRAGO_SECRETS` |
| Data location | The script builds a data path itself or writes into a platform directory |
| Module contract | A marked file lacks `Recipe`, a matching `name`, a mode, or `<Class>.main()` |
| Shared reads | `reads_common` names a recipe with no `shares` declaration |
| Isolation | A written path falls outside the view, or `frago` is called without `uses_frago_cli` |
| Page audit | A warning for absolute paths or home-derived write locations |

`validate` reports blocking findings as errors and exits non-zero. Page audit findings are warnings on a local machine; `frago recipe expose` blocks on them when a page opens to other readers.

## Command Reference

All 25 `frago recipe` subcommands, grouped by lifecycle. Run `frago recipe <command> --help` for the full flag list.

### Create and Validate

| Command | Purpose |
|---|---|
| `plan <name> --prompt\|--prompt-file` | Generate `spec.md` through a worker |
| `create <name> [--prompt\|--spec]` | Generate the recipe template from the spec |
| `validate <path> [--format json]` | Check fields, contract, secrets, and isolation |

### Discover and Run

| Command | Purpose |
|---|---|
| `list [--source user\|community\|all]` | List recipes by source and type |
| `info <name> [--source user\|community]` | Show metadata, inputs, and outputs |
| `run <name> --params <json>` | Execute a recipe; supports `--env`, `--timeout`, `--async` |
| `schedule <name> --interval <duration>` | Schedule recurring runs with optional `--max-runs` |
| `executions [--recipe <name>] [--format json]` | List recent executions |
| `execution <id>` | Show one execution record and its data |
| `cancel <id>` | Cancel a running execution |

Foreground recipes default to a 300-second timeout. If a recipe declares `daemon: true`, omitting `--timeout` runs it without that limit; an explicit `--timeout N` still applies, and `--timeout 0` means unlimited. Use `frago daemon` for supervised long-running recipes. Async and scheduled defaults are unchanged.

### Pages and Sharing

| Command | Purpose |
|---|---|
| `publish <name>` | Publish page state from stdin or `--state-file` |
| `open <name\|url> [--slot <name>]` | Open a recipe page in the WebUI |
| `expose <name>` | Set who may open a page and whose data they see |
| `unexpose <name>` | Take a page back off the public internet |
| `exposed` | List exposed pages and their access settings |
| `folder` | Manage WebUI folders: `list`, `add`, `rename`, `icon`, `move`, `rm`, `put`, `take` |

### Secrets and Data

| Command | Purpose |
|---|---|
| `secret set <key> [--recipe <name>]` | Write a secret through stdin |
| `set-secret <key> [--recipe <name>]` | Top-level form of the same stdin write |
| `reads` | Show `shares` and `reads_common` declarations and problems |
| `data-migrate [--apply] [--audit]` | Audit or copy old data onto the current layout |

### Community

| Command | Purpose |
|---|---|
| `install <source>` | Install `community:<name>` or a local directory |
| `uninstall <name>` | Remove a User or Community recipe after dependency checks |
| `update <name> \| --all` | Re-fetch installed recipes from their source |
| `search [query]` | Search the community repository |
| `share <name>` | Open a pull request against the community repository |

## Environment Variables and Secrets

![Environment variable priority](images/frago-env-priority.jpg)

Environment variables resolve from high to low priority:

1. `--env KEY=VALUE` on the command line
2. Workflow shared variables
3. Project-level `.frago/.env`
4. User-level `~/.frago/.env`
5. System environment
6. Defaults declared in `recipe.md`

The `env:` block declares expected variables and defaults:

```yaml
env:
  REPORT_TZ:
    required: false
    default: "Asia/Shanghai"
    description: "Timezone used in report headings"
```

Credentials do not travel through `.env` or `--env`. They use the `secrets:` schema, `recipes.local.json`, and `FRAGO_SECRETS` as a separate channel. The runner injects `FRAGO_SECRETS` after merging the environment, so a `.env` file cannot override it.

For workflow recipes, shared variables set by one step are visible to later steps. Use `--env` for a single run override and `env:` for a documented default. Keep `.env` files for non-secret settings such as timezone, locale, or feature flags.

## Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| `validate` says `uses_frago_cli` is missing | The script calls `frago` without the declaration | Add `uses_frago_cli: true` to `recipe.md` |
| `validate` says `FRAGO_SECRETS` is never referenced | `secrets:` is declared but the script ignores it | Read the JSON from `FRAGO_SECRETS` |
| `validate` says a dependent recipe does not exist | The workflow names a recipe absent on this machine | Install the dependency or fix its name |
| `validate` rejects `reads_common` | The producer does not exist or lacks `shares` | Add `shares: <subpath>` to the producer |
| A recipe cannot import `frago` | The sandbox keeps frago out of the view | Call a sub-recipe through `subprocess` and declare `uses_frago_cli` |
| A library fails to write a cache | The cache path sits outside the sandbox view | Point its cache variable into `self.data_dir` before import |
| A declared command fails on a new machine | No audit grant exists yet | Run `frago recipe run` once by hand to trigger the audit |
| A page opens blank | The recipe has never published state | Run the recipe or `frago recipe publish` first |
| `expose` refuses a page | The page audit found a blocking path | Remove absolute paths and home-derived writes |
| `list --source official` fails | Only `user`, `community`, and `all` are valid | Use `--source all` and filter by source in the output |

`frago book` carries the detailed authoring rules: `recipe-creation`, `recipe-fields`, `recipe-authoring`, `interactive-recipe`, `recipe-expose`, and `must-recipe-data`.

## AI-First Design Summary

Recipes are designed for agents to create and operate:

- **One contract for every recipe.** The same metadata fields, the same base class, and the same output shape across all recipes.
- **Validation before execution.** `validate` catches field errors, missing declarations, secret leaks, and sandbox violations.
- **Plain files on disk.** Recipes, state, and logs are readable JSON, YAML, and Python files.
- **Explicit boundaries.** The sandbox limits file paths, `secrets:` limits credentials, and `@export` limits cross-recipe calls.
- **Deterministic reruns.** The agent explores once; scheduled runs spend zero tokens.

## Related

- [Concepts](concepts.md) — digital employees, shared context, and guardrails
- [User Guide](user-guide.md) — daily commands and cockpit navigation
- [Browser Support](browser-support.md) — the signed-in browser and virtual desktop stage
- [Developer Guide](developer.md) — source map and driver contract
- [Server Deployment](server-deployment.md) — multi-account pages and production hosting
