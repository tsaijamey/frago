# Contributing to frago

frago is a local Agent OS for digital employees. Contributions are welcome from Python and React engineers, recipe authors, technical writers, and anyone who can explain a problem clearly.

## Ways to Contribute

| Path | Where it lands | Start here |
|---|---|---|
| **Community recipe** | `tsaijamey/frago-recipe-community` | `frago recipe create` then `validate` then `share` |
| **Docs and bilingual sync** | `README*.md` and `docs/` | Edit the English page and its `.zh-CN.md` pair |
| **Core code and WebUI** | `src/frago/` and `src/frago/client/` | [Developer Docs](docs/developer.md) |
| **New kernel driver** | `src/frago/agent_driver/drivers/` | `AgentDriver` contract in `src/frago/agent_driver/driver.py` |

## Two Tracks of Review

**Low-friction track.** Small bug fixes, documentation edits, typo fixes, and community recipes can go straight to a pull request. Keep the change focused and link any related issue.

**Discuss first track.** Open an issue or Discussion before changing the ontology model (`src/frago/ontology/`), core contracts, cross-module architecture, the main WebUI flows, or anything that changes default behavior for existing users. Describe the layer the change belongs to and check it against [Architecture North Star](docs/architecture-north-star.md).

## Reporting Issues

Include:

- `frago --version`
- `frago doctor` output
- Steps to reproduce and what you expected instead

Check for an existing issue first. For security problems, do not open a public issue; contact the maintainers privately.

## Community Recipes

Recipes do not need a fork of this repository. Create and test one locally, then share it:

```bash
frago recipe create my-recipe          # Generate a recipe from a spec or prompt
frago recipe validate ~/.frago/recipes/atomic/system/my-recipe  # Check fields, flow, and permissions
frago recipe share my-recipe           # Open a PR to the community repository
```

Read [Recipes](docs/recipes.md) before publishing. Declare credentials under `secrets:` and never commit API keys.

## Documentation and Bilingual Sync

Public docs are maintained in pairs: `name.md` is the English main file and `name.zh-CN.md` is the Chinese version. Update both when you can. If you can only update one, say so in the PR description.

Keep commands identical across both languages; only translate comments and surrounding prose. Check that links and anchors resolve on GitHub.

## Core Code and WebUI

Set up the environment with [Developer Docs](docs/developer.md):

```bash
git clone https://github.com/tsaijamey/frago.git
cd frago
uv sync --all-extras --dev
cd src/frago/client && npm ci && cd ../../..
```

Development notes:

- Python 3.13+ and Node.js 24+.
- Backend changes take effect on port `8093` with `uv run frago server restart`.
- Frontend hot reload runs at `src/frago/client` with `npm run dev`; production assets build with `npm run build`.
- `launch_guard` blocks `uv run frago <subcommand>` from the source tree to prevent version drift; `frago server` is the exception and is the supported path for local changes.

## New Kernel Drivers

All kernel-specific behavior lives under `src/frago/agent_driver/`. A new kernel implements the `AgentDriver` contract in `driver.py`, registers through `register_driver()`, and is imported in `drivers/__init__.py`. Add tests under `tests/agent_driver/`.

Do not add `if kernel == "..."` branches outside the driver package. The ontology defines seven capability facets that kernel drivers implement.

## Local Verification

Run these before opening a pull request. They match `.github/workflows/ci-tests.yml`. CI is triggered manually (`workflow_dispatch`), so local checks are the first line of defense.

```bash
uv run --no-sync pytest --no-cov tests/unit tests/arch -m "not perf"
cd src/frago/client && npm run lint && npm run type-check && npm test
uv run ruff check src tests
```

No browser or screen recording permission is required for the test suite.

## Pull Requests

- Keep one logical change per pull request.
- Write a clear title and describe what changed and why.
- Link the issue it fixes.
- Update docs or tests when behavior changes.

## Code of Conduct and License

By participating, you agree to follow the [Code of Conduct](CODE_OF_CONDUCT.md). Contributions are licensed under the [MIT License](LICENSE).
