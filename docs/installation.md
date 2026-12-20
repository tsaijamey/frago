# Installation

[简体中文](installation.zh-CN.md) · [Back to README](../README.md)

frago is a local Agent OS with resident digital employees. One command installs the runtime, starts the local service, and opens the cockpit with two built-in employees: `hr` and `personal-assistant`.

## Install in 30 Seconds

macOS and Linux:

```bash
curl -fsSL https://frago.ai/install.sh | sh
```

Windows (PowerShell):

```powershell
irm https://frago.ai/install.ps1 | iex
```

Optional flags for `install.sh`:

```bash
curl -fsSL https://frago.ai/install.sh | sh -s -- --cn        # mainland China mirrors
curl -fsSL https://frago.ai/install.sh | sh -s -- --official  # global official sources
curl -fsSL https://frago.ai/install.sh | sh -s -- --no-start  # install and verify only
```

On Windows, pass `-Source cn|official` or `-NoStart` to `install.ps1`.

What happens after the command:

1. The script installs `git`, `tmux`, `ffmpeg`, `uv`, Python 3.13, and `frago-cli`. The built-in CoreAgent needs no external CLI agent, and the script does not check for Node.js.
2. It starts the local service at `http://127.0.0.1:8093`.
3. It opens the cockpit. On first visit, `http://127.0.0.1:8093` enters the `#setup` wizard.

The `#setup` wizard covers three things: interface language, model provider and API key with a read-only connectivity test, and hook review. It does not cover the Feishu channel wizard, Chrome for Testing pre-download, or boot autostart.

- Boot autostart: run `frago autostart enable`.
- Feishu channel setup, headless initialization, or pre-pulling Chrome for Testing: run `frago init` on demand. The first `frago browser start` also fetches Chrome for Testing when needed.

## Verify and Diagnose

```bash
frago --version            # installed version
frago doctor               # read-only environment check
frago doctor --json        # machine-readable report
frago server status        # service status and bind address
```

`frago doctor` checks the runtime, `frago-core`, model profiles, port 8093, autostart, proxy settings, and browser availability. Run it first when something does not work.

## Daily Use

`frago start` starts the local service and opens the cockpit in a Chrome app mode window without browser chrome. If Chrome app mode is unavailable, it falls back to your default browser. `frago server start` starts the background daemon only and opens nothing.

Open `http://127.0.0.1:8093` at any time. The sidebar has ten sections: Tasks, Desktop, Pairs, Employees, Recipes, Todos, Schedules, Data, Files, and Settings. Start with the Employees page.

## Setup Wizard and frago init

Use this rule to choose the right entry:

- `#setup` handles language, model provider and API key, the read-only connectivity test, and hook review.
- `frago autostart enable` handles boot autostart. Check it with `frago autostart status`.
- `frago init` handles the Feishu channel wizard, headless initialization, and Chrome for Testing pre-download. It also seeds `hr` and `personal-assistant`.

`frago init` options:

```bash
frago init                     # interactive setup
frago init --non-interactive   # accept defaults
frago init --skip-deps         # skip browser pre-download
frago init --show-config       # print resolved configuration
frago init --reset             # reset configuration and rerun
```

`frago init` checks that `frago-core` is present and reports `claude-code`, `node`, and `tmux` as optional. It never installs Claude Code or another external CLI kernel.

## Upgrade and Uninstall

```bash
frago update                 # upgrade frago-cli from PyPI
frago update --check         # check for a newer release without installing
frago update --repo          # install the latest code from the GitHub repository
uv tool upgrade frago-cli    # upgrade through uv
uv tool uninstall frago-cli  # uninstall
```

Re-running the one-line installer also upgrades an existing install.

## Advanced Reference

<details>
<summary><b>Claude Code plugin or manual install (2 paths)</b></summary>

Claude Code plugin method:

```bash
/plugin marketplace add tsaijamey/how-to-install-frago
```

Manual install with `uv`:

```bash
# 1. Install uv
curl -LsSf https://astral.sh/uv/install.sh | sh

# 2. Install frago-cli
uv tool install frago-cli

# 3. Initialize what you need
frago init

# 4. Start the service and open the cockpit
frago start
```

Dependencies:

| Dependency | Version | Notes |
|---|---|---|
| Python | 3.13+ | Managed by uv; the one-line installer installs it |
| Node.js | 20+ | Optional; only for the external Claude Code kernel |
| Chrome for Testing | Latest | Fetched by frago into `~/.frago/tools/chrome-for-testing/`; falls back to installed Edge, Chromium, or Chrome |
| bubblewrap (`bwrap`) | System package | Linux only; required for recipe filesystem isolation |

</details>

<details>
<summary><b>frago init and server start responsibilities (2 scopes)</b></summary>

`frago init` handles interactive setup that the web wizard does not cover:

1. Checks dependencies: `frago-core` is required; `claude-code`, `node`, and `tmux` are optional and reported only.
2. Runs the optional channel wizard for external task sources such as Feishu.
3. Seeds the built-in employees `hr` and `personal-assistant`.
4. Initializes the browser environment and pre-pulls Chrome for Testing unless `--skip-deps` is passed.
5. Offers boot autostart; change it later with `frago autostart enable|disable|status`.

Server start is separate. When `frago server start` or `frago start` launches the service, the startup hook:

1. Writes bundled knowledge into `~/.frago/`: handbook topics, constitution and agent disciplines, hook rules, and CoreAgent instructions.
2. Deploys `frago-core` and registers hooks for Claude Code, OpenCode, Codex, and Antigravity.
3. Seeds the built-in employees if they are missing.
4. Cleans legacy hook scripts, slash commands, and skills left in `~/.claude/` by older versions.

</details>

<details>
<summary><b>Source build and desktop shell note</b></summary>

To run from source, see [Developer Docs](developer.md):

```bash
git clone https://github.com/tsaijamey/frago.git
cd frago
uv sync --all-extras --dev
```

`desktop/src-tauri/` contains the source of a Tauri v2 desktop shell. It is not yet distributed as an official installer package on GitHub Releases. `frago start` is the daily entry on every platform.

</details>

<details>
<summary><b>Install troubleshooting (6 common cases)</b></summary>

| Symptom | First check | Fix |
|---|---|---|
| Command not found after install | Open a new terminal, then run `frago --version` | Add the uv tool bin directory to `PATH` |
| Port 8093 already in use | `frago server status` | Stop the old process or run `frago server restart` |
| Cockpit asks for a model | `frago doctor` | Finish `#setup` or run `frago init --reset` |
| Chrome for Testing cannot download | `frago browser check` | Install Edge, Chromium, or Chrome as fallback |
| Recipes refuse to run on Linux | `which bwrap` | Install `bubblewrap` with your package manager |
| Autostart not active | `frago autostart status` | Run `frago autostart enable` |

</details>

Next: [User Guide](user-guide.md) · [Server Deployment](server-deployment.md)
