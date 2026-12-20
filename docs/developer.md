# Developer Docs

English · [简体中文](developer.zh-CN.md) · [Back to README](../README.md)

Developer entry point for frago, a local Agent OS. This page covers the v1.5.154 source map, local toolchain setup, the version-safe development loop, verification commands, and the `AgentDriver` extension contract.

## Source Map

The codebase lives under `src/frago/`. Each package has one responsibility; the table below stays at directory level with at most two entry files.

| Package | Responsibility | Entry files |
|---|---|---|
| `ontology/` | Operating ontology core. Single source [`frago.json`](../src/frago/ontology/frago.json) defines 80 domain classes in 11 groups and 25 kinetic action contracts. | `frago.json`, `contracts.py` |
| `employee/` | Digital employee posts, role bindings, ledger, and same-role clone dispatch. | `service.py`, `ledger.py` |
| `agent_driver/` | Kernel driver contract, warm session pool, transcript sync. Drives 5 active kernels and 7 capability facets. | `driver.py`, `drivers/__init__.py` |
| `recipes/` | Zero-token recipe registry, validation, and OS-level path isolation. | `runner.py`, `isolation.py` |
| `browser/` | Signed-in browser extension bridge and CDP track. | `extension/`, `cdp/` |
| `desktop/` | Virtual desktop stage, recording, voice, slides, and caption straps. | `stage.py` |
| `server/` | FastAPI and WebSocket server, daemon lifecycle, launch guards, bundled WebUI assets. | `app.py`, `launch_guard.py` |
| `client/` | React WebUI cockpit; builds into `src/frago/server/assets/`. | `package.json`, `vite.config.ts` |
| `cli/` | Click command tree for every `frago <command>`. | `main.py` |
| `bin/` | Precompiled `frago-core` binaries for `darwin-arm64`, `darwin-x86_64`, `linux-x86_64`, and `windows-x86_64`. | `frago-core` |
| `desktop/src-tauri/` (repo root) | Tauri v2 desktop shell source. Not yet distributed through GitHub Releases; `frago start` remains the daily entry. | `tauri.conf.json` |

Supporting packages sit alongside the map: `session/` (records, search, sync), `team/` (cross-machine pairing), `decision_inbox/` (non-blocking proposals), `def_/` (knowledge domains), `init/` (first-run setup), and `autostart/` (boot persistence).

For target layering, the dependency matrix, and the twelve `.importlinter` contracts, see [Architecture North Star](architecture-north-star.md). This page describes the current code; that page describes where the layering is heading.

## Local Setup

Requirements: Python 3.13+, `uv`, Node.js 24+, and Git. On Linux, install `bubblewrap` (`bwrap`) for recipe filesystem isolation. Building the Tauri shell additionally needs the Rust toolchain.

```bash
git clone https://github.com/tsaijamey/frago.git
cd frago
uv sync --all-extras --dev
cd src/frago/client && npm ci && cd ../../..
```

`uv sync --all-extras --dev` installs runtime dependencies, optional extras, and dev tools (`pytest`, `ruff`, `mypy`, `lint-imports`). `npm ci` installs the exact frontend versions from the lockfile.

## Development Workflow

Two installs exist on a developer machine: the source checkout `.venv` and the system-installed `frago`. Pairing repo code with the system server creates version drift that no user ever hits, so `src/frago/server/launch_guard.py` enforces three gates:

- **CLI guard.** `assert_cli_not_source_checkout` rejects `uv run frago <cmd>` from the source checkout for every subcommand except `server` (the packaging path) and `agy-hook`. `--help` stays readable, and tests set `FRAGO_ALLOW_CHECKOUT_CLI=1`.
- **Spawn token.** The daemon entry point requires `FRAGO_DAEMON_SPAWN_TOKEN`, which only sanctioned spawners set. A raw `python -m frago.server.runner --daemon` is refused.
- **System install.** `assert_system_install` refuses to start the daemon from the checkout `.venv`.

The only supported command to apply backend changes on port `8093` is:

```bash
# Rebuild the repo as the system frago, install it, and restart the server
uv run frago server restart
```

The command builds a local wheel from the checkout, installs it as the system `frago`, and hands over to it. Do not update the development environment through a separate global CLI install.

For frontend changes, work in `src/frago/client`:

```bash
# Hot reload on http://127.0.0.1:5173, proxying /api, /app, and /ws to 8093
npm run dev

# Production build into src/frago/server/assets/
npm run build
```

The dev server proxies to the installed backend on `8093`, so Python edits still need `uv run frago server restart`. Run `npm run build` before `uv run frago server restart` when shipping frontend assets.

## Tests and Static Checks

The repository contains 397 `test_*.py` files plus the frontend Vitest suite. No browser or screen-recording permission is needed. The backend and frontend commands match `.github/workflows/ci-tests.yml`:

```bash
# Backend unit and architecture tests (CI command)
uv run --no-sync pytest --no-cov tests/unit tests/arch -m "not perf"

# Frontend lint, type-check, and Vitest
cd src/frago/client && npm run lint && npm run type-check && npm test
```

Static checks:

```bash
uv run ruff check src tests        # Lint and import order
uv run mypy src/frago              # Static typing
uv run lint-imports                # Architecture contracts
scripts/check_arch.sh              # Report-only contract baseline
```

CI runs on manual `workflow_dispatch`, so local checks are the first line of defense. Driver tests live under `tests/agent_driver/`; ontology tests live under `tests/unit/ontology/`.

## Extending Agent Drivers

All kernel-specific behavior belongs under `src/frago/agent_driver/`. The contract in `src/frago/agent_driver/driver.py` keeps `if kernel == "..."` branches out of the rest of the codebase. Five kernels are active today: built-in `CoreAgent` (precompiled `frago-core` binary), `Claude Code`, `Codex`, `OpenCode`, and `Antigravity (agy)`.

Core contract types:

| Type | Role |
|---|---|
| `AgentDriver` | Frozen dataclass for one kernel: `agent_type`, `display_name`, `launch_command`, `ready_signal`, `submit`, `done_signal`, `extract`, plus optional probes such as `locate`, `completion_probe`, `needs_input_signal`, `exception_handlers`, and the seven capability facets |
| `LaunchCtx` | Launch inputs: `cwd`, `session_id`, `native_session_id`, `model`, and the merged `env` |
| `PaneMatcher` | Named regex that tests pane text for ready or done states via `matches(text)` |
| `CompletionVerdict` | Probe result: `done`, final `text`, dedupe `marker`, and `status` of `ok`, `needs_input`, or `error` |
| `ExceptionHandler` | One-time recovery: `trigger` matcher plus `action(session)` |
| `register_driver(driver)` | Registers by `agent_type`; re-registering the same key replaces the old driver |

A minimal driver skeleton:

```python
from frago.agent_driver.driver import AgentDriver, PaneMatcher, register_driver
from frago.agent_driver.tmux_session import TmuxAgentSession

def _submit(session: TmuxAgentSession, prompt: str) -> None:
    session.send_text(prompt)
    session.send_keys("Enter")

register_driver(
    AgentDriver(
        agent_type="my-agent",
        display_name="My Agent",
        launch_command=lambda ctx: f"my-agent --cwd {ctx.cwd}",
        ready_signal=PaneMatcher("ready", r"^❯ "),
        submit=_submit,
        done_signal=PaneMatcher("done", r"^❯ "),
        extract=lambda text: text,
    )
)
```

Registration path: add a module under `src/frago/agent_driver/drivers/` and import it in `drivers/__init__.py`. Importing `frago.agent_driver.drivers` triggers each module's `register_driver()` call, and `registered_drivers()` returns the snapshot used by upper layers. Built-in external drivers are `claude.py`, `codex.py`, `opencode.py`, and `agy.py`; `CoreAgent` runs through the precompiled binary and `coreagent_pane_host.py`.

The ontology defines seven orthogonal capability facets that a driver satisfies: `identity_probe`, `lifecycle_action`, `transcript_sync`, `awaiting_input_probe`, `busy_probe`, `context_watermark`, and `hook_injection`. See [Agent Cores](agent-cores.md) for the kernel matrix and profile activation.

Add tests under `tests/agent_driver/` and run:

```bash
uv run --no-sync pytest --no-cov tests/agent_driver
```

## Built-In Reference: frago book

`frago book` reads the operational knowledge base seeded into `~/.frago/book` from the packaged `src/frago/resources/book`. It stays in sync with the codebase and is the canonical guide when it disagrees with these docs.

```bash
frago book                  # Topic index and scenes
frago book --brief          # Compact list of topics
frago book recipe-authoring # Read one topic
```

Topics cover browser backends, recipe authoring, desktop stage, data-directory rules, and more.

## Documentation Index

| Page | What it covers |
|---|---|
| [README](../README.md) | Project overview, install, digital employees |
| [Installation](installation.md) | End-user install, upgrade, and troubleshooting |
| [User Guide](user-guide.md) | Cockpit navigation and daily commands |
| [Concepts](concepts.md) | Digital employees, shared context, recipes, guardrails |
| [Examples](examples.md) | End-to-end workflow scripts |
| [Agent Cores](agent-cores.md) | Five active kernels and profile activation |
| [Browser Support](browser-support.md) | Extension bridge and virtual desktop stage |
| [Recipes](recipes.md) | Zero-token deterministic execution and sandbox |
| [Server Deployment](server-deployment.md) | Self-hosted 7×24 deployment and security |
| [Architecture North Star](architecture-north-star.md) | Target layering and import contracts |
| [Design Principles](../DESIGN_PRINCIPLE.md) | Seven first principles and anti-goals |
| [Contributing](../CONTRIBUTING.md) | Contribution paths, review tracks, PR rules |
| [Code of Conduct](../CODE_OF_CONDUCT.md) | Community standards and reporting |

**Next**: [Architecture North Star](architecture-north-star.md) · [Server Deployment](server-deployment.md) · [Contributing](../CONTRIBUTING.md) · [Back to README](../README.md)
