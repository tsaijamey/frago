# Architecture North Star

English · [简体中文](architecture-north-star.zh-CN.md) · [Back to README](../README.md)

This page has two parts. The upper half maps the Agent OS as it exists in v1.5.154. The lower half defines the target layering, dependency rules, the twelve active `.importlinter` contracts, and the PR checklist for contributors.

## System Architecture Overview

```mermaid
flowchart TB
    subgraph L1["Layer 1 · Entry and Presentation"]
        CLI["cli/"]
        SRV["server/"]
        CLIENT["client/ (WebUI)"]
        VIEWER["viewer/"]
        CLI --> SRV
        CLIENT --> SRV
        VIEWER --> SRV
    end
    subgraph L2["Layer 2 · Domain Services"]
        EMP["employee/"]
        DOM["recipes/ · session/ · team/ · decision_inbox/"]
        SRV --> EMP
        SRV --> DOM
    end
    subgraph L3["Layer 3 · Operating Ontology Core"]
        ONT["ontology/ · frago.json"]
        EMP --> ONT
        DOM --> ONT
    end
    subgraph L4["Layer 4 · Workspaces and Kernel Adapters"]
        DRV["agent_driver/ · 5 kernels"]
        BRW["browser/"]
        DESK["desktop/"]
        EMP --> DRV
        DRV --> BRW
        DRV --> DESK
    end
    subgraph L5["Layer 5 · Cross-Layer Foundation"]
        INIT["init/ · config/ · autostart/"]
        FILES["files/ · watcher/ · compat"]
    end
```

Arrows show allowed dependency direction. The ontology core is one-way and zero-intrusion: domain modules depend on its contracts, while the meta-model imports no business module. Foundation modules sit under every layer.

### Core Modules and Invariants

| Module | Role | Key invariant |
|---|---|---|
| `ontology/` | Operating ontology core; single source [`frago.json`](../src/frago/ontology/frago.json) holds 80 domain classes in 11 groups and 25 kinetic action contracts | One-way and zero-intrusion: the meta-model imports no `cli/`, `server/`, or `client/`; runtime uses shadow projection |
| `employee/` | Digital employee posts, role bindings, ledger, clone dispatch | Never imports `server/` or `cli/`; clone cap is `depth=1` |
| `agent_driver/` | Driver contract, pool, transcript sync; 5 active kernels and 7 orthogonal capability facets | Never imports `server/` or `cli/`; missing default kernel exits with code 3 |
| `browser/` | Extension bridge and CDP tracks; `cdp/`, `extension/`, and `backends/` subpackages | Four contracts guard the subpackage edges |
| `desktop/` | Virtual desktop stage, recording, voice, slides, and caption straps | CDP ports are limited to 9222 and 9223 |
| `team/` | Cross-machine vibe teaming sessions | Separate from local employee handoffs |
| `decision_inbox/` | Non-blocking decision proposals | Scheduled sessions never emit interactive cards |
| `viewer/` | Server-backed feature layer | May import `server/`, never `cli/` |
| `client/` | Web UI in `src/frago/client/` | No Python imports; HTTP and WebSocket only |
| `recipes/` | Recipe registry, validation, sandboxed execution | Never imports `server/`, `cli/`, or `browser/` except one tolerated lazy call |
| `session/` | Session records, search, sync across kernels | Lower layer; never imports `server/` or `cli/` |
| `init/` | First-run setup, profile targets, autostart | Never imports `server/` or `cli/` |

The five active kernels are `CoreAgent` (built-in), `Claude Code`, `Codex`, `OpenCode`, and `Antigravity` (`agy`). The seven orthogonal capability facets are `identity_probe`, `lifecycle_action`, `transcript_sync`, `awaiting_input_probe`, `busy_probe`, `context_watermark`, and `hook_injection`.

## Target-State Layering and Dependency Matrix

Rows are source modules; columns are target modules. `allow` means an import is permitted, `forbid` means it is blocked, and `—` marks the diagonal.

| Source | cli | server | client | viewer | domain | ontology | drivers | foundation |
|---|---|---|---|---|---|---|---|---|
| **cli** | — | allow | forbid | forbid | allow | allow | allow | allow |
| **server** | forbid | — | forbid | allow | allow | allow | allow | allow |
| **client** | forbid | forbid | — | forbid | forbid | forbid | forbid | forbid |
| **viewer** | forbid | allow | forbid | — | allow | allow | forbid | allow |
| **domain** | forbid | forbid | forbid | forbid | allow | allow | allow | allow |
| **ontology** | forbid | forbid | forbid | forbid | forbid | allow | forbid | allow |
| **drivers** | forbid | forbid | forbid | forbid | forbid | allow | allow | allow |
| **foundation** | forbid | forbid | forbid | forbid | forbid | forbid | forbid | — |

Key invariants:

- Domain services are testable without `server/`, a browser, or a network; IO sits in adapters or foundation.
- `ontology/` is the single source of contracts; business modules depend on it, never the reverse.
- `client/` shares no code with Python and talks only over HTTP and WebSocket.
- Foundation modules depend on no upper layer.
- Workspace adapters (`agent_driver/`, `browser/`, `desktop/`) never import `server/` or `cli/`.

## Active `.importlinter` Contracts

`.importlinter` encodes twelve contracts. `scripts/check_arch.sh` runs `lint-imports` in report-only mode. The current violation count is a debt baseline, not a CI gate; a later phase will make it blocking.

| # | Contract | Rule |
|---|---|---|
| 1 | `browser-root` | `frago.browser` never imports `frago.server`, `frago.cli`, or `frago.recipes` |
| 2 | `browser-cdp` | `frago.browser.cdp` never imports `server/`, `cli/`, `recipes/`, or `browser/extension/` |
| 3 | `browser-extension` | `frago.browser.extension` never imports `server/`, `cli/`, `browser/cdp/`, or `browser/backends/` |
| 4 | `browser-backends` | `frago.browser.backends` never imports `server/`, `cli/`, or `recipes/` |
| 5 | `recipes-server` | `frago.recipes` never imports `server/` or `cli/` |
| 6 | `recipes-browser` | `frago.recipes` never imports `browser/` (one permanent tolerated lazy exception for `open_url`) |
| 7 | `agent_driver` | `frago.agent_driver` never imports `server/` or `cli/` |
| 8 | `viewer` | `frago.viewer` never imports `cli/`; `viewer/` to `server/` is legal |
| 9 | `session` | `frago.session` never imports `server/` or `cli/` |
| 10 | `init` | `frago.init` never imports `server/` or `cli/` |
| 11 | `employee` | `frago.employee` never imports `server/` or `cli/` |
| 12 | `layers` | `frago.cli` sits above `frago.server`; `cli/` may import `server/`, the reverse is forbidden |

<details>
<summary>Historical debt migration map (9 legacy paths)</summary>

| Current or historical location | Target location | Migration goal |
|---|---|---|
| `tools/sync_repo.py` (historical; sync now lives in `cloud/`) | `domains/sync/` + `adapters/fs/git.py` | Separate conflict rules from Git and file IO |
| `tools/deployment_planner.py` | `domains/workspace/planner.py` | Move pure workspace planning into a domain module |
| `tools/workspace.py` | `domains/workspace/` + `adapters/fs/` | Separate workspace rules from file operations |
| `browser/cdp/`, `browser/extension/`, `browser/backends/` (historical `chrome/` and top-level `cdp/`) | `adapters/chrome/` | Current code already sits under `browser/`; target state groups it as an adapter |
| `recipes/` | `domains/recipes/` + `runtime/recipes/` | Separate contract checks from execution orchestration and remove the reverse import to `server/` |
| `session/` | `domains/sessions/` + `adapters/fs/sessions_store.py` | Separate session semantics from local persistence |
| `run/` | `domains/runs/` + `adapters/fs/runs_store.py` | Separate Run lifecycle logic from storage |
| `server/services/agent_service.py` | `adapters/llm/claude_code_process.py` | Move external process wrapping down to the adapter layer |
| `init/`, `compat.py`, `client_manager.py` | `core/` | Move cross-layer basics into a zero-dependency foundation |

</details>

### Contract Verification

Run these checks after changing imports or adding a module:

```bash
uv run lint-imports                                           # Full contract report
scripts/check_arch.sh                                         # Report-only debt baseline
uv run --no-sync pytest --no-cov tests/arch/test_import_contracts.py
```

A new module must land in one layer of the matrix. Add an `.importlinter` contract in the same PR when it introduces a new boundary.

## Naming Conventions and PR Checklist

### Naming Conventions

- "Agent" refers only to an AI agent such as Claude Code or Codex, never to a pure logic class.
  - Good: `DeploymentPlanner`, `ClaudeCodeProcess`
  - Avoid: `DeploymentAgent`, `AgentService`
- "Service" is reserved for thin orchestration under `server/services/`. Pure business logic carries no `Service` suffix.
- "Manager" is used sparingly. Prefer a named responsibility such as `TabGroupManager`; split `SessionManager` into narrower classes.

### PR Ownership Checklist

- [ ] Identify the owning layer in the matrix above before writing code.
- [ ] Confirm the import direction against the twelve contracts.
- [ ] Run `uv run lint-imports` or `scripts/check_arch.sh` and record the violation delta.
- [ ] Run `uv run --no-sync pytest --no-cov tests/arch/test_import_contracts.py`.
- [ ] If the change touches `ontology/`, pass the ontology admission gates and add a kinetic action contract when needed.
- [ ] If a new module is added, update this page and `.importlinter`.
- [ ] In the PR description, name the candidate layer and one counterexample ("why not layer X").

## Revision History

- 2026-05-06: v0 target-state layering and contract baseline.
- 2026-11-28: public release under `docs/`, shared by contributors and contract tests.
- 2026-12-17: v1.5.154 update adds the five-layer Agent OS map, ontology figures, kernel facets, and the twelve active contracts.

**Next**: [Concepts](concepts.md) · [Developer Guide](developer.md) · [Design Principles](../DESIGN_PRINCIPLE.md) · [Back to README](../README.md)
