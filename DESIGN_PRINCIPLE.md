# Frago Design Principles

English · [简体中文](DESIGN_PRINCIPLE.zh-CN.md)

frago is an operating system for AI agents. Models change often. The files, rules, and records a team builds should not have to change with them.

These seven principles govern how frago is built: from how a digital employee keeps its role when the kernel changes to why a working run becomes deterministic code.

---

## 1. Build the Operating System, Not the Model

frago does not train models. It gives models a place to work: roles, files, rules, browser tabs, a desktop, and schedules that outlive any one session.

The built-in `CoreAgent` runs directly on your own API key, so a fresh install works without another CLI. `Claude Code`, `Codex`, `OpenCode`, and `Antigravity` (`agy`) plug in through the same driver contract. No kernel is privileged, including ours.

If the configured default kernel is unavailable, frago exits with code `3`. It never switches kernels without telling you.

The ontology defines seven capability facets that every kernel implements: `identity_probe`, `lifecycle_action`, `transcript_sync`, `awaiting_input_probe`, `busy_probe`, `context_watermark`, and `hook_injection`.

A kernel is a driver, not a host. It reads the same post, data folder, and rules as any other kernel.

---

## 2. Separate Durable Posts (+R) from Swappable Kernels (~R)

A digital employee is a post (`+R`): duties, boundaries, data folders, knowledge domains, recipes, and a ledger. A kernel binding (`~R`) is which model drives that post today.

Posts are durable. Kernels are replaceable. Swap the kernel and the post keeps its rules, memory, and work history.

This split lives in the ontology, the single source of truth at `src/frago/ontology/frago.json`. The model defines 80 domain classes in 11 groups and 25 action contracts. Every employee action, guardrail, and projection reads from that model.

No feature adds a parallel state file or bypasses the model. When a new requirement cannot be expressed in the current model, the model changes first, through its admission gates, before business code does.

---

## 3. Give Agents the Local Environment

Most agent tools choose between locked-down sandboxes that block actual work and permission prompts on every command. frago uses explicit boundaries instead.

- **Files have a home.** Artifacts land under `~/.frago/data/<subject>/<YYYYMMDD>-<slug>/`.
- **Roles have boundaries.** A post declares what it owns and what it hands off.
- **Rules run before delivery.** Static rules, hooks, and `LightAgent` review work at defined checkpoints.
- **The browser is already signed in.** `frago browser` reuses your session in color-coded tab groups.
- **The desktop is a stage.** `frago desktop` runs GUI work and recordings on a background virtual screen.

The goal is to let agents work on the same machine and files you use, without stealing your mouse or hiding what they do.

---

## 4. Externalize Memory into Four Searchable Layers

A stateless model has no memory between sessions. frago keeps memory outside the model in four plain, inspectable layers:

1. **Data folders** (`~/.frago/data`): reports, scripts, and artifacts.
2. **Domain knowledge** (`frago def`): constraints and lessons saved by domain.
3. **Session memory** (`frago session`): searchable transcripts from past runs.
4. **Todos** (`frago todo`): work handed between sessions and employees.

Memory lives in files you can read, grep, back up, and move. It does not require a hosted vector database or a vendor account.

When an employee starts a new session, it reads the folders and records it needs instead of asking you to repeat the brief.

The four layers are independent. You can delete one, back it up, or move it without touching the others.

---

## 5. Explore Once, Solidify into Zero-Token Code

An agent is good at finding a path through a new task. It is a poor choice for repeating the same task every day.

Once an employee works out a flow, `frago recipe` freezes it into code. Later runs execute deterministically at zero token cost. Recipes declare their secrets, request only the permissions they need, and run inside kernel-level path isolation (`bwrap` on Linux, `sandbox-exec` on macOS).

The agent explores. The recipe repeats. Each run makes the next one cheaper and more predictable.

Recipes are ordinary files under `~/.frago/recipes/`. You can inspect, version, share, or delete them like any other code.

---

## 6. Parallel Work with Human Judgment at Forks

Work should run in parallel without turning into a swarm. An execution-role employee can start isolated same-role clones with `frago employee clone`, each in its own working directory such as a `git worktree`. Clones inherit the post's rules and report back when done.

Clones cannot spawn their own clones (`depth=1`). The number stays bounded, and the work tree stays readable.

Humans are asked only where judgment matters. When a decision is ready, an employee hands over a decision card (`frago app ask`). Non-blocking items go to the decision inbox (`frago app propose`); command-by-command permission popups are not the default.

Clones are visible in the cockpit task tree, so parallel work stays easy to inspect.

---

## 7. Local-First and Zero Prior Configuration

A new user on a clean machine should not need to know the directory layout, install a second CLI, or edit config files before the first task.

The one-line installer adds the CLI and the built-in `CoreAgent`, starts the local service, and opens the cockpit at `http://127.0.0.1:8093`. The `#setup` wizard sets language, model provider, API key, runs a read-only connectivity test, and reviews hooks.

All data, ledgers, recipes, and sessions stay on your machine under `~/.frago/`. Nothing requires a frago cloud account.

When a default fails, frago reports the failure and the next step. It does not silently switch kernels, skip a missing dependency, or rely on a developer's local setup.

Nothing in the default path asks for a cloud login, a Node.js install, or a manual config edit.

---

## How These Principles Fit Together

The kernel layer is replaceable, the post layer is durable, and the memory layer is plain files. The execution layer is deterministic code plus two workspaces, and the guardrail layer reviews work and asks you only at key forks.

When a proposed feature conflicts with one of these principles, the principle wins. If a feature needs a new exception, change the model and document the trade-off first.

---

## Anti-Goals

frago deliberately does not build the following:

- **A cloud multi-tenant black box.** A frago server serves one owner or one trusted team. It is not a public SaaS platform.
- **A drag-and-drop workflow graph.** Workflows are written by agents exploring the local environment, then frozen into code. You do not draw the graph up front.
- **Unbounded recursive clones.** Clones are capped at `depth=1`. No infinite recursion and no runaway swarm.
- **A kernel lock-in layer.** The built-in `CoreAgent` is a default, not a requirement. Any supported kernel can drive any post.
- **A hidden memory store.** Memory stays in plain local files that you can inspect and export.

---

## Further Reading

- [Core Concepts](docs/concepts.md)
- [Architecture North Star](docs/architecture-north-star.md)
- [README](README.md)
- [Contributing](CONTRIBUTING.md)
