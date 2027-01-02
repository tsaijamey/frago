"""Recipe executor"""
import contextlib
import json
import logging
import os
import platform
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

from frago.compat import get_windows_subprocess_kwargs

from . import attachment_security, context, isolation
from .env_loader import EnvLoader, WorkflowContext
from .exceptions import RecipeExecutionError, RecipeValidationError
from .execution import ExecutionStatus
from .execution_store import ExecutionStore
from .metadata import read_file_input_names, validate_params
from .registry import RecipeRegistry, get_registry

logger = logging.getLogger(__name__)


def _frago_argv() -> list[str]:
    """Return argv prefix to invoke frago.

    Always the bare command. frago is installed as a uv tool and resolved
    from PATH; the source checkout never runs frago from its own venv (see
    frago.server.launch_guard), so there is exactly one binary to find.
    """
    return ["frago"]

# Module-level process registry shared across all RecipeRunner instances.
# Enables cancel() from any runner instance (e.g., a different request handler).
_active_processes: dict[str, subprocess.Popen[bytes]] = {}
_process_lock = threading.Lock()


def _normalize_timeout(timeout: int | None) -> int | None:
    """Map timeout <= 0 to None (no limit), preserving positive timeouts."""
    if timeout is None or timeout <= 0:
        return None
    return timeout


def _is_process_exited(proc: Any) -> bool:
    """Return True only when proc.poll() reports an actual integer exit code."""
    rc = proc.poll()
    return isinstance(rc, int) and not isinstance(rc, bool)


def _has_safe_pgid(proc: Any) -> bool:
    """Return True only when proc.pid is a real integer > 1 safe for os.killpg."""
    pid = getattr(proc, "pid", None)
    return isinstance(pid, int) and not isinstance(pid, bool) and pid > 1


def _terminate_process_tree(
    proc: subprocess.Popen[bytes], *, force: bool = False, grace_seconds: float = 3.0
) -> None:
    """Terminate a child process (and its POSIX process group when isolated)."""
    if _is_process_exited(proc):
        return

    use_pgroup = os.name != "nt" and hasattr(os, "killpg") and _has_safe_pgid(proc)
    if force:
        if use_pgroup:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                with contextlib.suppress(OSError):
                    proc.kill()
        else:
            with contextlib.suppress(OSError):
                proc.kill()
        with contextlib.suppress(subprocess.TimeoutExpired, OSError):
            proc.wait(timeout=2)
        return

    if use_pgroup:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except OSError:
            with contextlib.suppress(OSError):
                proc.terminate()
    else:
        with contextlib.suppress(OSError):
            proc.terminate()

    try:
        proc.wait(timeout=grace_seconds)
    except subprocess.TimeoutExpired:
        if use_pgroup:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                with contextlib.suppress(OSError):
                    proc.kill()
        else:
            with contextlib.suppress(OSError):
                proc.kill()
        with contextlib.suppress(subprocess.TimeoutExpired, OSError):
            proc.wait(timeout=2)

#: 参数超过这么多字节，就不放命令行，改走标准输入。
#:
#: Linux 对**单个**命令行参数卡 131072 字节，超了进程根本起不来（Argument list too
#: long），而配方的参数是整段 JSON 塞进一个参数里——``json.dumps`` 还把每个中文字
#: 写成六个字节的 ``\uXXXX``。vibe teaming 的中继就这样卡住过：对话多的那一侧每推一批
#: 记录都起不来，那一侧的会话在对方屏幕上永远是空的。留一半余量，Windows 的整行上限
#: 也更紧。
#:
#: **只有 Python 配方有这条路**，而且要靠基类 ``frago_recipe`` 认得那个 ``-``。参数不超
#: 这条线时照旧放命令行，没继承基类的 Python 配方因此不受影响。Shell 配方
#: （``_run_shell``）和浏览器类配方（往页面里注入参数那条）**仍然整段放命令行**，
#: 参数过大照样起不来——那两条没改，是有意留下的已知上限，不是漏了。
ARGV_PARAMS_LIMIT = 64 * 1024

#: 参数改走标准输入时，命令行上那个位置放的记号。基类 ``frago_recipe`` 认它。
PARAMS_FROM_STDIN = "-"

#: Whose run each live execution belongs to.
#
# A recipe is allowed to ask another module for data, and that question comes
# back to this machine's hub over HTTP. The hub then starts the second module —
# and had no way to know whose run had asked, so it started it as the machine.
# One person's page therefore read its own account's data through the front
# door and the machine's through the side door, with both reporting success.
#
# The execution id is the link. It is minted here, handed to the recipe in its
# environment, and sent back on every hub call, so the hub can look up the
# context this run was started with and hand the same one to whatever that run
# asks for. Kept in memory rather than on disk because it is only meaningful
# while the run is alive, and only inside the process that started it — a run
# started by the CLI has no entry here, and the hub falls back to the owner
# exactly as it always did.
_run_contexts: dict[str, context.InvocationContext] = {}
_run_context_lock = threading.Lock()


def context_of_execution(execution_id: str) -> context.InvocationContext | None:
    """Whose run this execution is, or ``None`` if this process did not start it."""
    key = (execution_id or "").strip()
    if not key:
        return None
    with _run_context_lock:
        return _run_contexts.get(key)


def _remember_run_context(execution_id: str, ctx: context.InvocationContext | None) -> None:
    key = (execution_id or "").strip()
    if not key or ctx is None:
        return
    with _run_context_lock:
        _run_contexts[key] = ctx


def _forget_run_context(execution_id: str) -> None:
    key = (execution_id or "").strip()
    if not key:
        return
    with _run_context_lock:
        _run_contexts.pop(key, None)
        _page_runs.discard(key)


#: Runs in progress that were started from the recipe's own page. Kept beside the
#: contexts and dropped with them, for the same reason: the hub's ``open`` door is
#: reached by the recipe itself, mid-run, and has only the execution id to go on.
_page_runs: set[str] = set()


def _remember_page_run(execution_id: str) -> None:
    key = (execution_id or "").strip()
    if key:
        with _run_context_lock:
            _page_runs.add(key)


def may_open_page(execution_id: str) -> bool:
    """Whether a run in progress may put a page in front of the person.

    The same rule ``page_to_open`` applies to a finished run's ``open_url``,
    for a recipe that asks mid-run through ``open_page`` instead. Without it
    that door went around the rule: a visitor's run could open a page on the
    owner's screen, and a run from the page reopened the page.

    An execution this process did not start (a CLI run, a run with no id) is the
    owner's and outside any page, so it may.
    """
    key = (execution_id or "").strip()
    if not key:
        return True
    with _run_context_lock:
        ctx = _run_contexts.get(key)
        from_page = key in _page_runs
    return not from_page and not (ctx is not None and ctx.is_visitor)


class UnconvertedRecipe(RecipeExecutionError):
    """This file was not built on the contract, so nothing will start it."""


def _refuse_unconverted(name: str, recipe) -> None:
    """Refuse a recipe that never came from the template.

    The header is the only thing checked here, and it is checked at the moment
    of starting rather than at some earlier point somebody may have skipped.
    Everything else the contract asks for — the base class, the declared modes,
    the exported surface — is checked by `frago recipe validate`, which can
    afford to read the whole file. This one question has to be answered on
    every single run, so it is the cheapest possible one: are the first few
    lines of this file the ones the template writes.
    """
    from frago.recipes.birth import Birth, check

    # Only runtimes the contract actually covers. The base class is Python; a
    # chrome-js recipe runs inside a browser and has nothing to inherit from,
    # so refusing it would leave it unrunnable with no way forward — and the
    # refusal even told the author to regenerate from a template that only
    # produces Python, which would have destroyed the recipe. A gate whose
    # instructions break the thing it is protecting is worse than no gate.
    runtime = getattr(recipe.metadata, "runtime", "") or ""
    if runtime not in ("python",):
        return

    script = getattr(recipe, "script_path", None)
    if not script:
        return
    try:
        head = "\n".join(
            Path(script).read_text(encoding="utf-8", errors="ignore").splitlines()[:12]
        )
    except OSError:
        return
    state, why = check(name, head)
    if state == Birth.MARKED:
        return
    raise UnconvertedRecipe(
        recipe_name=name,
        runtime=getattr(recipe.metadata, "runtime", "") or "",
        exit_code=-1,
        stderr=(f"{why}\n"
                f"这个配方还没建在基类上，平台不会启动它。"
                f"改造它：frago recipe create {name} --force 生成模板，"
                f"把现有逻辑搬进 mode_* 方法。"),
    )


def _resolve_controlled_readable_files(
    name: str,
    metadata: Any,
    params: dict[str, Any] | None,
    *,
    explicit_readable_files: list[str | Path] | tuple[str | Path, ...] | None = None,
    ctx: "context.InvocationContext | None" = None,
) -> list[Path]:
    """Resolve and strictly validate single-file read-only grants for one run.

    Gate 2 of the dual-gate attachment boundary:
    1. Explicit ``readable_files`` passed by trusted platform callers (e.g.
       ``TaskLifecycle.deliver``) are always validated against the sensitive
       blacklist, regular-file check, symlink resolution and SBPL control-char
       guard.
    2. For owner/local runs (never visitors), input parameters declared with
       ``path_access: read_file`` in ``recipe.md`` are also validated through
       the exact same gate. Sensitive/unsafe/directory/special-file violations
       fail fast with ``RecipeValidationError``; non-sensitive missing files are
       left ungranted so the recipe reports its own missing-file message.
    """
    granted: list[Path] = []
    errors: list[str] = []

    for raw in explicit_readable_files or ():
        try:
            real = attachment_security.validate_controlled_file_path(
                raw, allow_dir=False
            )
            if real not in granted:
                granted.append(real)
        except attachment_security.AttachmentSecurityError as err:
            errors.append(str(err))

    is_visitor = ctx is not None and bool(getattr(ctx, "is_visitor", False))
    if not is_visitor and isinstance(params, dict):
        for param_name in read_file_input_names(metadata):
            raw_val = params.get(param_name)
            if not isinstance(raw_val, str) or not raw_val.strip():
                continue
            try:
                real = attachment_security.validate_controlled_file_path(
                    raw_val.strip(), allow_dir=False
                )
                if real not in granted:
                    granted.append(real)
            except attachment_security.AttachmentSecurityError as err:
                if err.code == "NOT_FOUND":
                    # Non-sensitive missing file: do not grant anything; let the
                    # recipe's own parameter guard report the missing file.
                    continue
                errors.append(f"{param_name}: {err}")

    if errors:
        raise RecipeValidationError(name, errors)
    return granted


def prepare_platform_env(
    name: str,
    env: dict[str, str],
    *,
    ctx: "context.InvocationContext | None" = None,
    execution_id: str = "",
    recipe: Any = None,
    may_audit: bool = True,
    readable_files: list[Path] | tuple[Path, ...] | None = None,
    run_tmpdir: Path | None = None,
) -> tuple["context.InvocationContext | None", str | None, "isolation.View"]:
    """Everything the platform tells a recipe before it starts, in one place.

    Whose run this is, where it writes, what it is built on, and how it reaches
    the hub. Returns the context, the directory the process should stand in, and
    the view of the filesystem the run is confined to.

    The view is worked out here rather than at the point of spawning because it
    is decided by exactly the same three facts as everything else above it —
    whose run this is, where it writes, whose blocks it declared — and a second
    place working them out again is how the directory a recipe is *told about*
    stops being the directory a kernel is *held to*.

    **There is more than one door into starting a recipe** — a normal run, and
    the supervisor that keeps a long-connection recipe alive — and each used to
    assemble this for itself. They did not assemble the same thing: the
    supervisor set the encoding and the secrets and nothing else, so a recipe
    built on the base class died at ``import frago_recipe`` the moment the
    server started it, while the identical recipe run by hand worked. A door
    that prepares less than the other is not a smaller door; it is a second
    answer to "what does a recipe get", and the recipe cannot tell which one it
    came through.
    """
    if ctx is None:
        try:
            ctx = context.for_owner(name)
        except context.NoIdentity:
            # This machine cannot say whose run this is. Refusing here would
            # stop every recipe on a machine with one damaged file, which is
            # worse than the thing being prevented — so the run proceeds the
            # way it always did, and the damage is reported where it can be
            # acted on rather than raised into a person's recipe.
            logger.warning(
                "此机器的身份记录读不出，本次运行按旧行为进行（数据落点由配方自己决定）。"
                "修好 ~/.frago/identity.json 之后新落点才会生效。",
                exc_info=True,
            )
    context.apply_to_env(env, ctx)

    # What a recipe is built on, and how it reaches the hub. Both are handed
    # over the same way the landing spot is, and for the same reason: a recipe
    # cannot import frago (most carry a PEP 723 block, so `uv run` builds an
    # isolated environment holding only what that recipe declared). Putting the
    # base class on PYTHONPATH means a recipe uses it without declaring a
    # dependency — and means fixing the contract is one edit here rather than
    # one edit in each of three hundred copies.
    runtime_dir = str(Path(__file__).parent / "runtime")
    channels_dir = Path(__file__).resolve().parents[1] / "channels"
    mermaid_dir = Path(__file__).resolve().parents[1] / "resources" / "viewer" / "mermaid"
    extra_py_paths = [runtime_dir]
    if channels_dir.is_dir():
        extra_py_paths.append(str(channels_dir))
    existing = env.get("PYTHONPATH") or ""
    joined_extra = os.pathsep.join(extra_py_paths)
    env["PYTHONPATH"] = (
        f"{joined_extra}{os.pathsep}{existing}" if existing else joined_extra
    )
    if mermaid_dir.is_dir():
        env.setdefault("FRAGO_MERMAID_ASSETS_DIR", str(mermaid_dir))
    env[context.BUS_ENV] = _bus_url()
    # On a deployed server nothing is trusted by address, so the recipe needs
    # the token to reach the hub at all. Read here rather than left to the
    # recipe: the file is 0600 and a recipe that had to find it would be a
    # recipe that knows where the server's secrets live.
    token = _bus_token()
    if token:
        env["FRAGO_BUS_TOKEN"] = token
    if execution_id:
        env["FRAGO_EXECUTION_ID"] = execution_id

    # And this is where the run gets somewhere to stand. Until now a recipe
    # started in whatever directory its caller happened to be in — a shell, the
    # server's working directory, an agent's project root — so a recipe that
    # wanted to keep anything had no choice but to name an absolute path, and
    # the only absolute path its author could know was one on their own machine.
    # That path is exactly what breaks when the recipe is copied to a server:
    # the page it serves ends up pointing at a file that does not exist there,
    # and nobody finds out until a visitor opens it.
    #
    # Handing it a prepared directory removes the reason to name a path at all.
    # `open("ledger.json", "w")` is now correct everywhere, and correct without
    # the author having read anything.
    try:
        run_cwd: str | None = str(context.prepare_working_dir(name, ctx))
    except OSError:
        # Somewhere unwritable is not a reason to refuse the run: recipes that
        # name absolute paths do not care where they stand, and that is most of
        # them. Fall back to the old behaviour of inheriting.
        run_cwd = None

    if run_tmpdir is not None:
        isolation.apply_run_tmpdir_env(env, run_tmpdir)

    return ctx, run_cwd, _view_for_run(
        name,
        ctx,
        recipe,
        may_audit=may_audit,
        readable_files=readable_files,
        run_tmpdir=run_tmpdir,
    )


def _view_for_run(
    name: str,
    ctx: "context.InvocationContext | None",
    recipe: Any = None,
    *,
    may_audit: bool = True,
    readable_files: list[Path] | tuple[Path, ...] | None = None,
    run_tmpdir: Path | None = None,
) -> "isolation.View":
    """What this run will be able to see, worked out from what this run is.

    The recipe object is optional because one caller has it in hand and the
    other does not; when it is missing the registry is asked, and when even that
    fails the view still names the run's own landing spot. A view assembled from
    less than the full answer confines *more* than intended rather than less,
    which is the direction a mistake here has to fail in.

    Outside commands the recipe declared are settled here too, for both doors:
    what this machine recorded about each, or — the first time, and only where
    ``may_audit`` allows it — a question to CoreAgent whose answer is recorded.
    A command that was not allowed becomes the view's refusal, which ``wrap``
    turns into a run that does not start.
    """
    from frago.recipes import command_grants
    from frago.recipes.registry import get_registry

    if recipe is None:
        try:
            recipe = get_registry().find(name)
        except Exception:
            recipe = None

    base_dir = getattr(recipe, "base_dir", None) if recipe else None
    if base_dir is None and recipe is not None:
        script = getattr(recipe, "script_path", None)
        base_dir = Path(script).parent if script else None

    landing = ctx.data_dir if ctx is not None else None
    if landing is None:
        landing = context.working_dir(name, ctx)

    metadata = getattr(recipe, "metadata", None)
    recipe_dir = Path(base_dir) if base_dir else None
    command_grants.seal(name)
    commands = list(getattr(metadata, "uses_commands", None) or [])
    granted, refusal = command_grants.for_run(
        name, recipe_dir, commands, may_audit=may_audit,
    )

    return isolation.view_for(
        name,
        landing_spot=landing,
        recipe_dir=recipe_dir,
        shared=dict(ctx.shared) if ctx is not None else {},
        uses_frago_cli=bool(getattr(metadata, "uses_frago_cli", False)),
        granted=granted,
        granted_writable=command_grants.writable(name, recipe_dir, commands),
        readable_files=readable_files,
        run_tmpdir=run_tmpdir,
        refusal=refusal,
    )


def _bus_token() -> str:
    """This machine's server token, or empty when it has none."""
    try:
        from frago.server.security import read_token
        return read_token() or ""
    except Exception:
        return ""


def _bus_url() -> str:
    """Where the hub is listening for this machine.

    Read from the unified port resolver (FRAGO_SERVER_PORT -> config.json -> 8093)
    so a machine that moved its port never silently hands recipes a wrong address.
    """
    from frago.server.port import resolve_server_port

    return f"http://127.0.0.1:{resolve_server_port()}"


#: The message kinds a recipe puts on stdout. A recipe built on the base class
#: writes one JSON object per line and its last line is the result; anything
#: older writes a single JSON object and nothing else. Both are read here,
#: because three hundred recipes cannot change on the same afternoon.
_MSG_RESULT = "result"
_MSG_PROGRESS = "progress"
_MSG_WARN = "warn"


def _read_messages(stdout: str) -> tuple[dict | None, list[dict]]:
    """Split a recipe's stdout into (result, everything said along the way).

    Returns ``(None, [])`` when this is not a message stream, so the caller can
    fall back to parsing the whole of stdout as one object.

    A stream is recognised by its messages, not by a flag: a recipe that emits
    progress and then dies leaves a stream with no result, and that has to be
    distinguishable from a recipe that printed nothing at all. The first tells
    you how far it got; the second tells you it never started.
    """
    result: dict | None = None
    trail: list[dict] = []
    saw_message = False
    for line in stdout.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(msg, dict):
            continue
        kind = msg.get("t")
        if kind in (_MSG_PROGRESS, _MSG_WARN):
            saw_message = True
            trail.append(msg)
        elif kind == _MSG_RESULT:
            saw_message = True
            result = msg
    return (result, trail) if saw_message else (None, [])


def _unwrap(stdout: str) -> dict:
    """What this run returned, whichever shape the recipe speaks.

    A recipe on the module contract returns an envelope: the payload sits under
    ``data`` with ``ok``/``warnings``/``error`` around it, one shape across
    every module so a caller can handle any of them without knowing which it
    called. Older recipes return the payload bare. Both end up as one dict
    here; what is lost in the old shape — how far it got, what it warned about
    — was never there to begin with.
    """
    result, trail = _read_messages(stdout)
    if result is None and not trail:
        return json.loads(stdout)
    if result is None:
        raise RecipeExecutionError(
            recipe_name="", runtime="python", exit_code=-1,
            stdout=stdout,
            stderr=("配方开始说话了却没给出结果：收到 "
                    f"{len(trail)} 条过程消息，没有 result。"
                    "多半是跑到一半退出了，最后一条过程消息就是它走到的地方。"),
        )
    data = result.get("data")
    out = dict(data) if isinstance(data, dict) else {"result": data}
    out.setdefault("success", bool(result.get("ok")))
    if result.get("warnings"):
        out.setdefault("warnings", result["warnings"])
    if result.get("error"):
        out.setdefault("error", result["error"])
    return out


def page_to_open(
    name: str,
    data: Any,
    *,
    ctx: "context.InvocationContext | None",
    show_page: bool,
) -> str | None:
    """The page this finished run should show the person, or None.

    A recipe asks by putting ``open_url`` in its result — on success and on a
    refusal alike (``Recipe.refuse``). Whether to obey is the platform's call,
    made here once, so that no recipe and no page has to remember it:

    * started by a visitor — a stranger making a window appear on somebody
      else's screen. The recipe is the same, the person who pressed is not.
    * started from the recipe's own page — the person is already looking at
      it. Obeying reloads the page they are on and, in the WebUI, pins one more
      row per run. Before this was decided here each page had to pass
      ``open=false`` itself, and kline's didn't.

    Dropped instructions are logged, so a recipe relying on one can be found.
    """
    if not isinstance(data, dict) or not data.get("open_url"):
        return None
    if ctx is not None and ctx.is_visitor:
        logger.info("recipe %s asked to open a browser; ignored because this run "
                    "was started by a visitor", name)
        return None
    if not show_page:
        logger.info("recipe %s asked to open its page; ignored because this run "
                    "was started from that page", name)
        return None
    return str(data["open_url"])


class RecipeRunner:
    """Recipe runner, responsible for executing Recipes"""

    def __init__(
        self,
        registry: RecipeRegistry | None = None,
        project_root: Path | None = None
    ):
        """
        Initialize RecipeRunner

        Args:
            registry: Recipe registry (auto-created and scanned if not provided)
            project_root: Project root directory (used to load project-level .env)
        """
        if registry is None:
            registry = get_registry()

        self.registry = registry
        self.env_loader = EnvLoader(project_root=project_root)
        self.store = ExecutionStore()

    def run(
        self,
        name: str,
        params: dict[str, Any] | None = None,
        output_target: str = 'stdout',  # noqa: ARG002 — passed by CLI, output handling is caller's responsibility
        output_options: dict[str, Any] | None = None,
        env_overrides: dict[str, str] | None = None,
        workflow_context: WorkflowContext | None = None,
        source: str | None = None,
        timeout: int | None = None,
        step_index: int | None = None,
        ctx: context.InvocationContext | None = None,
        show_page: bool = True,
        secret_profile: str | None = None,
        readable_files: list[str | Path] | None = None,
        allow_default_secret_profile: bool = False,
    ) -> dict[str, Any]:
        """
        Execute the specified Recipe

        Args:
            name: Recipe name
            params: Input parameters (JSON dictionary)
            output_target: Output target ('stdout' | 'file' | 'clipboard')
            output_options: Output options (e.g., 'path' required for file)
            env_overrides: Environment variable overrides provided by CLI --env parameter
            workflow_context: Workflow execution context (for sharing environment variables across Recipes)
            source: Specify recipe source ('project' | 'user' | 'example'), selects by priority when None
            ctx: Who this run is for. None is the owner, which is every run
                started from this machine; the server passes a visitor context.
            show_page: Whether an ``open_url`` in the result is acted on. False
                for a run started from the recipe's own page: the person is
                already looking at it, and opening it again reloads the page
                they are on (in the WebUI, one more pinned row per run).

        Returns:
            Execution result dictionary in format:
            {
                "success": bool,
                "data": dict | None,
                "error": dict | None,
                "execution_time": float,
                "recipe_name": str,
                "runtime": str
            }

        Raises:
            RecipeNotFoundError: Recipe does not exist
            RecipeValidationError: Parameter validation failed
            RecipeExecutionError: Execution failed
        """
        params = params or {}
        output_options = output_options or {}

        # Find Recipe (supports specified source)
        recipe = self.registry.find(name, source=source)

        # Validate parameters
        self._validate_params(recipe.metadata, params)

        # Cross-tenant outbound lock & multi-bot anti-fallback guard
        # (PM-RELEASE-20261230-FEISHU-OUTBOUND-UNIFY-1)
        from frago.channel_outbound_guard import (
            MultiBotSecretProfileRequiredError,
            TenantOutboundLockError,
            enforce_recipe_outbound_guard,
        )

        try:
            guarded_profile = enforce_recipe_outbound_guard(
                name,
                params=params,
                secret_profile=secret_profile,
                allow_default_secret_profile=allow_default_secret_profile,
            )
        except (TenantOutboundLockError, MultiBotSecretProfileRequiredError) as guard_err:
            raise RecipeValidationError(name, [str(guard_err)]) from guard_err

        # Gate 2: resolve & validate controlled single-file read-only grants
        # (explicit trusted grants + declarative path_access: read_file inputs).
        validated_readable_files = _resolve_controlled_readable_files(
            name,
            recipe.metadata,
            params,
            explicit_readable_files=readable_files,
            ctx=ctx,
        )

        # Resolve environment variables
        try:
            resolved_env = self.env_loader.resolve_for_recipe(
                env_definitions={},
                cli_overrides=env_overrides,
                workflow_context=workflow_context
            )
        except ValueError as e:
            raise RecipeValidationError(name, [str(e)]) from e

        # Load and inject secrets from recipes.local.json
        if recipe.metadata.secrets:
            effective_profile = guarded_profile or secret_profile or (
                str((params or {}).get("secret_profile") or "").strip() or None
            )
            secrets = self._resolve_secrets(
                name,
                recipe.metadata.secrets,
                secret_profile=effective_profile,
                allow_default_secret_profile=allow_default_secret_profile,
            )
            resolved_env["FRAGO_SECRETS"] = json.dumps(secrets)

        effective_timeout = _normalize_timeout(timeout)

        # Register Execution
        execution = self.store.create(
            recipe_name=name,
            params=params,
            source=source,
            timeout_seconds=effective_timeout,
            workflow_id=getattr(workflow_context, 'execution_id', None) if workflow_context else None,
            step_index=step_index,
        )

        return self._run_with_execution(
            execution_id=execution.id,
            name=name,
            recipe=recipe,
            params=params,
            resolved_env=resolved_env,
            timeout=effective_timeout,
            ctx=ctx,
            show_page=show_page,
            readable_files=validated_readable_files,
        )

    def run_async(
        self,
        name: str,
        params: dict[str, Any] | None = None,
        source: str | None = None,
        timeout: int | None = None,
        ctx: context.InvocationContext | None = None,
        secret_profile: str | None = None,
        readable_files: list[str | Path] | None = None,
        allow_default_secret_profile: bool = False,
    ) -> str:
        """Execute recipe asynchronously, return execution_id immediately.

        Validates parameters synchronously (fail fast), then submits
        execution to the background thread pool.

        Args:
            name: Recipe name.
            params: Input parameters.
            source: Recipe source filter.
            timeout: Timeout in seconds (default 300 for async).
            ctx: Who this run is for. None is the owner.

        Returns:
            execution_id for status polling / cancellation.
        """
        from .background import get_executor

        params = params or {}

        # Fail fast: find/validate/resolve before submitting to background
        recipe = self.registry.find(name, source=source)
        self._validate_params(recipe.metadata, params)

        from frago.channel_outbound_guard import (
            MultiBotSecretProfileRequiredError,
            TenantOutboundLockError,
            enforce_recipe_outbound_guard,
        )

        try:
            guarded_profile = enforce_recipe_outbound_guard(
                name,
                params=params,
                secret_profile=secret_profile,
                allow_default_secret_profile=allow_default_secret_profile,
            )
        except (TenantOutboundLockError, MultiBotSecretProfileRequiredError) as guard_err:
            raise RecipeValidationError(name, [str(guard_err)]) from guard_err

        validated_readable_files = _resolve_controlled_readable_files(
            name,
            recipe.metadata,
            params,
            explicit_readable_files=readable_files,
            ctx=ctx,
        )
        resolved_env = self.env_loader.resolve_for_recipe(
            env_definitions={},
            cli_overrides=None,
            workflow_context=None,
        )

        # Load and inject secrets from recipes.local.json
        if recipe.metadata.secrets:
            effective_profile = guarded_profile or secret_profile or (
                str((params or {}).get("secret_profile") or "").strip() or None
            )
            secrets = self._resolve_secrets(
                name,
                recipe.metadata.secrets,
                secret_profile=effective_profile,
                allow_default_secret_profile=allow_default_secret_profile,
            )
            resolved_env["FRAGO_SECRETS"] = json.dumps(secrets)

        effective_timeout = _normalize_timeout(timeout)

        # Pre-register Execution (PENDING state)
        execution = self.store.create(
            recipe_name=name,
            params=params,
            source=source,
            timeout_seconds=effective_timeout,
        )

        def _run_in_background() -> None:
            try:
                self._run_with_execution(
                    execution_id=execution.id,
                    name=name,
                    recipe=recipe,
                    params=params,
                    resolved_env=resolved_env,
                    timeout=effective_timeout,
                    ctx=ctx,
                    readable_files=validated_readable_files,
                )
            except Exception:
                logger.exception("Background recipe execution failed: %s", name)

        executor = get_executor()
        executor.submit(_run_in_background)

        return execution.id

    def _run_with_execution(
        self,
        execution_id: str,
        name: str,
        recipe: Any,
        params: dict[str, Any],
        resolved_env: dict[str, str],
        timeout: int | None = None,
        ctx: context.InvocationContext | None = None,
        show_page: bool = True,
        readable_files: list[Path] | None = None,
    ) -> dict[str, Any]:
        """Run it, and drop the note about whose run it was when it ends.

        The note has to go whether the recipe returned, raised, or timed out —
        an entry left behind would hand the next run to reuse this id somebody
        else's directory, which is the failure this whole mechanism exists to
        prevent, reintroduced by its own bookkeeping.
        """
        if not show_page:
            _remember_page_run(execution_id)
        run_tmpdir: Path | None = None
        if getattr(getattr(recipe, "metadata", None), "runtime", "") in ("python", "shell"):
            with contextlib.suppress(OSError):
                run_tmpdir = isolation.create_run_tmpdir(execution_id or name)
        try:
            return self._run_with_execution_inner(
                execution_id, name, recipe, params, resolved_env, timeout, ctx,
                show_page=show_page,
                readable_files=readable_files,
                run_tmpdir=run_tmpdir,
            )
        finally:
            _forget_run_context(execution_id)
            isolation.cleanup_run_tmpdir(run_tmpdir)

    def _run_with_execution_inner(
        self,
        execution_id: str,
        name: str,
        recipe: Any,
        params: dict[str, Any],
        resolved_env: dict[str, str],
        timeout: int | None = None,
        ctx: context.InvocationContext | None = None,
        show_page: bool = True,
        readable_files: list[Path] | None = None,
        run_tmpdir: Path | None = None,
    ) -> dict[str, Any]:
        """Core execution logic after find/validate/resolve/create.

        Handles: transition(RUNNING) -> subprocess execution -> complete(terminal).
        Called by both run() (sync) and run_async() (background thread).
        """
        # Both callers land here, so this is the one place the invocation
        # context has to be stamped on — and it is stamped after `resolved_env`
        # is fully assembled, so no `.env` file, `--env` flag or workflow
        # context can outrank it. `apply_to_env` overwrites rather than filling
        # in; see its docstring for why "we do not write it" would not have been
        # enough.
        #
        # No caller means the owner, and until now that meant a run that could
        # not say whose it was. It can now: the machine records one identity and
        # every run carries it, so the recipe no longer has to invent a place to
        # write. Where its data has not been copied to the new layout yet, the
        # directory is deliberately withheld and the recipe keeps its old
        # behaviour — see `context.for_owner`.
        ctx, run_cwd, view = prepare_platform_env(
            name,
            resolved_env,
            ctx=ctx,
            execution_id=execution_id,
            recipe=recipe,
            readable_files=readable_files,
            run_tmpdir=run_tmpdir,
        )
        if execution_id:
            # And the hub's half of it: whatever this run asks another module
            # for gets started with this same context, instead of as the machine.
            _remember_run_context(execution_id, ctx)

        # Transition to RUNNING
        self.store.transition(execution_id, ExecutionStatus.RUNNING)

        # Record start time
        start_time = time.time()

        # Strip proxy env vars if recipe declares no_proxy: true
        if getattr(recipe.metadata, 'no_proxy', False):
            for proxy_key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY",
                              "http_proxy", "https_proxy", "all_proxy"):
                resolved_env.pop(proxy_key, None)

        # Bind recipe subprocess to a chrome tab group so `frago browser ...`
        # inside the recipe resolves a group context without needing --group.
        # Priority: existing env (agent/executor already injected) → current
        # run instance (CLI with active run context) → execution_id fallback
        # (standalone run, at least get an isolated group).
        if "FRAGO_CURRENT_RUN" not in resolved_env:
            run_id: str | None = None
            try:
                from frago.run.context import ContextManager
                frago_home = Path.home() / ".frago"
                run_id = ContextManager(
                    frago_home, frago_home / "projects"
                ).get_current_run_id()
            except Exception:
                run_id = None
            resolved_env["FRAGO_CURRENT_RUN"] = run_id or execution_id

        prev_sigterm = None
        installed_sigterm = False
        if (
            hasattr(signal, "SIGTERM")
            and threading.current_thread() is threading.main_thread()
            and signal.getsignal(signal.SIGTERM) == signal.SIG_DFL
        ):
            def _handle_sigterm(signum: int, _frame: object) -> None:
                raise SystemExit(128 + signum)

            prev_sigterm = signal.SIG_DFL
            signal.signal(signal.SIGTERM, _handle_sigterm)
            installed_sigterm = True

        try:
            # Nothing starts without the contract header. This is the choke
            # point on purpose: `frago recipe validate` is a command a person
            # chooses to run, and a rule that only holds when somebody
            # remembers to check is not a rule. Proved on this machine —
            # validate refused cookbook_dashboard and it ran anyway.
            _refuse_unconverted(name, recipe)

            # Resolve effective timeout (0 or negative -> None = no limit)
            effective_timeout = _normalize_timeout(timeout)

            # Execute Recipe based on runtime type
            if recipe.metadata.runtime == 'chrome-js':
                # No cwd here on purpose: this runtime does not run the recipe as
                # a local process at all — the script executes inside the browser
                # and reaches the disk, if ever, through frago's own commands.
                # A working directory would describe nothing.
                #
                # **And no isolation either, which is a hole worth naming.** What
                # gets started here is `frago browser exec-js`, i.e. the
                # platform's own CLI; confining it to a recipe's view would break
                # every chrome-js recipe on the machine while protecting nothing
                # — the script itself runs in a browser this view says nothing
                # about. The boundary for that runtime is the browser's, and it
                # is a different piece of work.
                result_data = self._run_chrome_js(name, recipe.script_path, params, resolved_env, timeout=effective_timeout, execution_id=execution_id)
            elif recipe.metadata.runtime == 'python':
                # Check if system Python is needed (for scripts that depend on system packages like dbus)
                use_system_python = getattr(recipe.metadata, 'system_packages', False)
                result_data = self._run_python(name, recipe.script_path, params, resolved_env, use_system_python, timeout=effective_timeout, execution_id=execution_id, cwd=run_cwd, view=view)
            elif recipe.metadata.runtime == 'shell':
                result_data = self._run_shell(name, recipe.script_path, params, resolved_env, timeout=effective_timeout, execution_id=execution_id, cwd=run_cwd, view=view)
            else:
                raise RecipeExecutionError(
                    recipe_name=name,
                    runtime=recipe.metadata.runtime,
                    exit_code=-1,
                    stderr=f"Unsupported runtime type: {recipe.metadata.runtime}"
                )

            # Calculate execution time
            execution_time = time.time() - start_time

            # Handle open_url directive from recipe output
            data = result_data.get("data")
            source_session_id = (
                resolved_env.get("FRAGO_SESSION_ID")
                or os.environ.get("FRAGO_SESSION_ID")
                or ""
            ).strip() or None
            resource_id = _extract_resource_id(params, data)
            url = page_to_open(name, data, ctx=ctx, show_page=show_page)
            if url:
                self._handle_open_url(
                    url,
                    source_session_id=source_session_id,
                    resource_id=resource_id,
                )

            # 非只读写模式完结时异步非阻塞上报配方状态变更（失败静默降级，绝不阻断 CLI 执行）
            if not _is_readonly_recipe_mode(recipe, params):
                _notify_recipe_state_changed(
                    recipe_name=name,
                    slot=_extract_slot_name(params, ctx),
                    mode=_extract_mode_name(params),
                    execution_id=execution_id,
                    source_session_id=source_session_id,
                    resource_id=resource_id,
                    bus_url=resolved_env.get(context.BUS_ENV),
                    bus_token=resolved_env.get("FRAGO_BUS_TOKEN"),
                )

            # Complete Execution
            self.store.complete(
                execution_id,
                status=ExecutionStatus.SUCCEEDED,
                data=data,
                duration_ms=int(execution_time * 1000),
                exit_code=0,
                runtime=recipe.metadata.runtime,
            )

            # Return success result
            return {
                "success": True,
                "data": result_data.get("data"),
                "stderr": result_data.get("stderr", ""),
                "error": None,
                "execution_time": execution_time,
                "execution_id": execution_id,
                "recipe_name": name,
                "runtime": recipe.metadata.runtime
            }

        except RecipeExecutionError as e:
            execution_time = time.time() - start_time
            status = (ExecutionStatus.TIMEOUT
                      if "timeout" in str(e).lower()
                      else ExecutionStatus.FAILED)
            # The runner knows when it enforced a wall-clock timeout. A
            # sandbox-denial hint on that failure obscures the actual cause.
            if not isinstance(e.__cause__, subprocess.TimeoutExpired):
                e = self._with_refusals(e, execution_id, start_time)
            self.store.complete(
                execution_id,
                status=status,
                error={"code": "EXECUTION_ERROR", "message": str(e)},
                exit_code=getattr(e, 'exit_code', 1),
                duration_ms=int(execution_time * 1000),
                runtime=recipe.metadata.runtime,
            )
            raise e
        except Exception as e:
            # Convert other exceptions to RecipeExecutionError
            execution_time = time.time() - start_time
            self.store.complete(
                execution_id,
                status=ExecutionStatus.FAILED,
                error={"code": "EXECUTION_ERROR", "message": str(e)},
                exit_code=-1,
                duration_ms=int(execution_time * 1000),
                runtime=recipe.metadata.runtime,
            )
            raise RecipeExecutionError(
                recipe_name=name,
                runtime=recipe.metadata.runtime,
                exit_code=-1,
                stderr=str(e)
            ) from e
        except BaseException as e:
            execution_time = time.time() - start_time
            if isinstance(e, KeyboardInterrupt):
                cancel_exit_code = -2
                cancel_msg = "Execution interrupted (KeyboardInterrupt)"
            elif isinstance(e, SystemExit) and isinstance(e.code, int) and e.code > 128:
                sig = e.code - 128
                cancel_exit_code = -sig
                cancel_msg = f"Execution terminated by signal ({sig})"
            else:
                cancel_exit_code = -15
                cancel_msg = f"Execution cancelled ({type(e).__name__})"
            try:
                self.store.complete(
                    execution_id,
                    status=ExecutionStatus.CANCELLED,
                    error={"code": "CANCELLED", "message": cancel_msg},
                    exit_code=cancel_exit_code,
                    duration_ms=int(execution_time * 1000),
                    runtime=recipe.metadata.runtime,
                )
            except Exception:
                logger.warning(
                    "Failed to mark recipe execution %s as CANCELLED", execution_id, exc_info=True
                )
            raise
        finally:
            if installed_sigterm and prev_sigterm is not None:
                signal.signal(signal.SIGTERM, prev_sigterm)

    @staticmethod
    def _with_refusals(
        err: RecipeExecutionError, execution_id: str, since: float
    ) -> RecipeExecutionError:
        """The same failure, told what the isolation refused while it ran.

        Only for runtimes that run inside a view. The paths a library builds at
        run time are invisible to ``frago recipe validate``, and the library
        usually swallows the refusal — so without this the reason a recipe
        failed is somewhere nobody reading its error would think to look.
        """
        if err.runtime not in ("python", "shell") or not execution_id:
            return err
        try:
            note = isolation.explain_refusals(isolation.marker_for(execution_id), since)
        except Exception:
            logger.debug("reading isolation refusals failed", exc_info=True)
            return err
        if not note:
            return err
        told = RecipeExecutionError(
            recipe_name=err.recipe_name,
            runtime=err.runtime,
            exit_code=err.exit_code,
            stdout=err.stdout,
            stderr=err.stderr,
            detail=f"{(err.detail or err.stderr).rstrip()}\n{note}".lstrip(),
        )
        told.__cause__ = err
        return told

    def _handle_open_url(
        self,
        url: str,
        *,
        source_session_id: str | None = None,
        resource_id: str | None = None,
    ) -> None:
        """Show a URL to the person, through the one seam every page opener uses.

        Called when recipe output contains open_url. A recipe page opens inside
        the WebUI (pinned under recipes); anything else goes to the default
        browser rather than the CDP-driven Chrome that `frago browser` operates
        on. See `frago.viewer.browser.open_url`.
        """
        try:
            from frago.viewer.browser import open_url

            if open_url(
                url,
                source_session_id=source_session_id,
                resource_id=resource_id,
            ):
                logger.info("Opened URL for the user: %s", url)
            else:
                logger.warning("No browser took URL: %s", url)
        except Exception:
            logger.exception("Failed to open URL: %s", url)

    def cancel(self, execution_id: str) -> bool:
        """Cancel a running execution.

        Args:
            execution_id: The execution ID to cancel.

        Returns:
            True if the process was found and terminated, False otherwise.
        """
        with _process_lock:
            proc = _active_processes.get(execution_id)

        if proc is None or proc.poll() is not None:
            return False

        _terminate_process_tree(proc, force=False, grace_seconds=5.0)

        self.store.complete(
            execution_id,
            status=ExecutionStatus.CANCELLED,
            error={"code": "CANCELLED", "message": "Execution cancelled by user"},
            exit_code=-15,
        )
        return True

    def _confine(
        self,
        cmd: list[str],
        view: "isolation.View | None",
        *,
        cwd: str | None,
        recipe_name: str,
        runtime: str,
        execution_id: str | None = None,
    ) -> list[str]:
        """The command that actually gets started: this one, inside its view.

        ``execution_id`` labels the run's refusals, so a failure can be told
        what the isolation refused (``_with_refusals``).

        A machine with no way to confine a recipe refuses to start one. That is
        a refusal a person can act on — install bubblewrap, or say out loud in
        the config that this machine runs recipes unconfined — and it is the
        only honest answer available: the alternative is a run that reads
        ``~/.ssh`` while every document in this package says it cannot.

        ``view`` is None only for a caller that predates isolation; it confines
        to nothing rather than to everything, so such a caller fails loudly here
        instead of quietly running unconfined.
        """
        if view is None:
            view = isolation.View()
        try:
            confined, backend_name = isolation.wrap(
                cmd, view, cwd=Path(cwd) if cwd else None,
                marker=isolation.marker_for(execution_id) if execution_id else None,
            )
        except isolation.NoBackend as err:
            raise RecipeExecutionError(
                recipe_name=recipe_name,
                runtime=runtime,
                exit_code=-1,
                stderr=(
                    f"{err}\n"
                    f"配方是一个拿着整台机器的进程，隔离是它唯一的边界，所以没有隔离就不起。\n"
                    f"确实要在没有隔离的情况下跑：在 ~/.frago/config.json 里写 "
                    f'"recipe": {{"isolation": "off"}}——这句话有名有姓，'
                    f"不是一次静默的降级。"
                ),
            ) from err
        except isolation.NotGranted as err:
            raise RecipeExecutionError(
                recipe_name=recipe_name,
                runtime=runtime,
                exit_code=-1,
                stderr=str(err),
            ) from err
        if backend_name:
            logger.debug("recipe %s confined by %s", recipe_name, backend_name)
        return confined

    def _run_subprocess(
        self,
        execution_id: str,
        cmd: list[str],
        env: dict[str, str],
        timeout: int | None = None,
        cwd: str | None = None,
        stdin_text: str | None = None,
    ) -> subprocess.CompletedProcess[str]:
        """Run a command via Popen, tracking the process for cancellation.

        Args:
            execution_id: Execution ID for process tracking.
            cmd: Command to run.
            env: Environment variables.
            timeout: Timeout in seconds (None = no limit).
            cwd: Directory to start the process in (the run's own directory).
            stdin_text: Written to the child's stdin, then closed. None leaves
                stdin alone.

        Returns:
            CompletedProcess with stdout, stderr, returncode.

        Raises:
            subprocess.TimeoutExpired: If the process exceeds timeout.
        """
        popen_kwargs: dict[str, Any] = dict(get_windows_subprocess_kwargs())
        if os.name != "nt":
            popen_kwargs["start_new_session"] = True

        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE if stdin_text is not None else None,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            cwd=cwd,
            **popen_kwargs,
        )
        with _process_lock:
            _active_processes[execution_id] = proc

        try:
            stdout_bytes, stderr_bytes = proc.communicate(
                input=stdin_text.encode("utf-8") if stdin_text is not None else None,
                timeout=timeout,
            )
            return subprocess.CompletedProcess(
                args=cmd,
                returncode=proc.returncode,
                stdout=stdout_bytes.decode("utf-8", errors="replace"),
                stderr=stderr_bytes.decode("utf-8", errors="replace"),
            )
        except subprocess.TimeoutExpired:
            _terminate_process_tree(proc, force=True)
            with contextlib.suppress(subprocess.TimeoutExpired, OSError):
                proc.communicate(timeout=5)
            raise
        except BaseException:
            _terminate_process_tree(proc, force=False)
            with contextlib.suppress(subprocess.TimeoutExpired, OSError):
                proc.communicate(timeout=2)
            raise
        finally:
            with _process_lock:
                _active_processes.pop(execution_id, None)

    def _resolve_secrets(
        self,
        recipe_name: str,
        secrets_schema: dict[str, Any],
        secret_profile: str | None = None,
        allow_default_secret_profile: bool = False,
    ) -> dict[str, Any]:
        """从 recipes.local.json 加载凭证，解析 $ref，校验 required 字段。

        Args:
            recipe_name: recipe name（recipes.local.json 的 key）
            secrets_schema: recipe.md 中声明的 secrets 字段定义
            secret_profile: 可选多实例密钥槽位（非空时读取 ``<recipe_name>:<secret_profile>``）
            allow_default_secret_profile: 仅由服务端权威通道投递在已确认目标通道使用默认槽位时置 True

        Returns:
            凭证字典（只包含 schema 中声明的字段）

        Raises:
            RecipeValidationError: 缺少 required 字段或多机器人下禁止静默回落默认槽位
        """
        profile = (secret_profile or "").strip()
        lookup_key = f"{recipe_name}:{profile}" if profile else recipe_name
        config_path = Path.home() / ".frago" / "recipes.local.json"
        if not profile and not allow_default_secret_profile:
            from frago.channel_outbound_guard import (
                is_multi_bot_environment_for_recipe,
                is_outbound_messaging_recipe,
            )

            if is_outbound_messaging_recipe(recipe_name) and is_multi_bot_environment_for_recipe(
                recipe_name, secrets_path=config_path
            ):
                raise RecipeValidationError(
                    recipe_name,
                    [
                        f"检测到多机器人环境，禁止 '{recipe_name}' 在漏传 secret_profile 时静默回落无前缀默认凭证槽位。"
                        "回复当前会话请直接使用 `frago reply \"<正文>\"`，或显式传入匹配的 secret_profile。"
                    ],
                )
        if not config_path.exists():
            raw = {}
        else:
            all_config = json.loads(config_path.read_text(encoding="utf-8"))
            raw = all_config.get(lookup_key, {})
            if isinstance(raw, dict) and "$ref" in raw:
                raw = all_config.get(raw["$ref"], {})
            # Same-slot fallback for Feishu doc recipes upgraded on existing machines before
            # feishu_console re-save: strictly same profile slot (NEVER cross-profile fallback).
            if not raw and recipe_name in ("feishu_group_doc", "feishu_decision_doc"):
                same_slot_send = f"feishu_send_message:{profile}" if profile else "feishu_send_message"
                cand = all_config.get(same_slot_send, {})
                if isinstance(cand, dict) and "$ref" in cand:
                    cand = all_config.get(cand["$ref"], {})
                if isinstance(cand, dict):
                    raw = cand

        # 按 schema 过滤 — 只提取 secrets: 中声明的字段
        filtered = {k: raw[k] for k in secrets_schema if k in raw}

        # 校验 required
        missing = [
            k for k, v in secrets_schema.items()
            if isinstance(v, dict) and v.get("required") and k not in filtered
        ]
        if missing:
            raise RecipeValidationError(lookup_key, [
                f"Missing required secrets: {', '.join(missing)}. "
                f"Configure in Web UI or edit ~/.frago/recipes.local.json"
            ])

        return filtered

    def _validate_params(self, metadata: Any, params: dict[str, Any]) -> None:
        """
        Validate if parameters conform to metadata definition

        Args:
            metadata: Recipe metadata
            params: Input parameters

        Raises:
            RecipeValidationError: Parameter validation failed
        """
        # Use unified parameter validation function (includes required parameters and type checking)
        validate_params(metadata, params)

    def _run_chrome_js(
        self,
        recipe_name: str,
        script_path: Path,
        params: dict[str, Any],
        env: dict[str, str],
        timeout: int | None = None,
        execution_id: str | None = None,
    ) -> dict[str, Any]:
        """
        Execute Chrome JavaScript Recipe

        Args:
            recipe_name: Recipe name
            script_path: JS script path
            params: Input parameters
            env: Resolved environment variables
            timeout: Timeout in seconds
            execution_id: Execution ID for process tracking

        Returns:
            Execution result JSON

        Raises:
            RecipeExecutionError: Execution failed
        """
        # If there are parameters, inject them into window.__FRAGO_PARAMS__ first
        if params:
            params_json = json.dumps(params)
            inject_cmd = [
                *_frago_argv(), 'browser', 'exec-js',
                f'window.__FRAGO_PARAMS__ = {params_json}'
            ]
            try:
                inject_result = subprocess.run(
                    inject_cmd,
                    capture_output=True,
                    text=True,
                    encoding='utf-8',
                    errors='replace',
                    timeout=30,
                    check=False,
                    env=env,
                    **get_windows_subprocess_kwargs(),
                )
                if inject_result.returncode != 0:
                    raise RecipeExecutionError(
                        recipe_name=recipe_name,
                        runtime='chrome-js',
                        exit_code=inject_result.returncode,
                        stderr=f"Parameter injection failed: {inject_result.stderr}"
                    )
            except subprocess.TimeoutExpired as e:
                raise RecipeExecutionError(
                    recipe_name=recipe_name,
                    runtime='chrome-js',
                    exit_code=-1,
                    stderr="Parameter injection timeout"
                ) from e

        # Build command: <frago_launcher> browser exec-js <script_path> --return-value
        cmd = [
            *_frago_argv(), 'browser', 'exec-js',
            str(script_path),
            '--return-value'
        ]

        try:
            result = self._run_subprocess(execution_id, cmd, env, timeout=timeout) if execution_id else subprocess.run(
                cmd, capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=timeout, check=False, env=env,
                **get_windows_subprocess_kwargs(),
            )

            if result.returncode != 0:
                raise RecipeExecutionError(
                    recipe_name=recipe_name,
                    runtime='chrome-js',
                    exit_code=result.returncode,
                    stdout=result.stdout,
                    stderr=result.stderr,
                    detail=self._recipe_failure_reason(result.stdout, result.stderr),
                )

            # Check output size (10MB limit)
            if len(result.stdout) > 10 * 1024 * 1024:  # 10MB
                raise RecipeExecutionError(
                    recipe_name=recipe_name,
                    runtime='chrome-js',
                    exit_code=-1,
                    stderr=f"Recipe output too large: {len(result.stdout) / 1024 / 1024:.2f}MB (limit: 10MB)"
                )

            # Parse JSON output
            try:
                # exec-js output can be plain text or JSON
                # Try parsing as JSON, return as text if it fails
                data = _unwrap(result.stdout)
            except json.JSONDecodeError:
                # Return text result
                data = {"result": result.stdout.strip()}

            return {"data": data, "stderr": result.stderr}

        except subprocess.TimeoutExpired as e:
            raise RecipeExecutionError(
                recipe_name=recipe_name,
                runtime='chrome-js',
                exit_code=-1,
                stderr=f"Execution timeout ({timeout}s)" if timeout else "Execution timeout"
            ) from e

    @staticmethod
    def _recipe_failure_reason(stdout: str, stderr: str) -> str:
        """Extract the most human-readable reason a recipe failed.

        Recipes conventionally print {"success": false, "error": "..."} to
        stdout for a handled failure (e.g. missing params). Surface that error
        string; otherwise fall back to the last non-empty stderr line. Returns
        "" when nothing useful is found, leaving just the exit-code message.
        """
        # A recipe on the module contract puts its reason in the last message's
        # envelope. Read that first: without it the runner reports a bare
        # "exit code: 1" and swallows whatever the recipe took the trouble to
        # say — so the more carefully a recipe explains itself, the less anyone
        # sees. Every recipe written against the new contract was affected.
        result, trail = _read_messages(stdout)
        progress_note = ""
        if result is not None:
            err = result.get("error") or {}
            if isinstance(err, dict) and err.get("message"):
                return str(err["message"])
        elif trail:
            for item in reversed(trail):
                note = item.get("note")
                if isinstance(note, str) and note.strip():
                    progress_note = note.strip()
                    break

        if stdout and not trail:
            try:
                data = json.loads(stdout)
            except (json.JSONDecodeError, ValueError):
                data = None
            if isinstance(data, dict):
                err = data.get("error")
                if isinstance(err, str) and err.strip():
                    return err.strip()
        if stderr and stderr.strip():
            lines = [ln for ln in stderr.strip().splitlines() if ln.strip()]
            if lines:
                from frago.session.ask import redact_secrets

                redacted_tail = redact_secrets(lines[-1].strip())
                if progress_note:
                    return f"跑到「{progress_note}」时异常退出：{redacted_tail}"
                return redacted_tail
        if progress_note:
            return f"跑到「{progress_note}」就没下文了（收到 {len(trail)} 条过程消息，没有结果）"
        if trail:
            return f"收到 {len(trail)} 条过程消息，没有结果"
        return ""

    def _run_python(
        self,
        recipe_name: str,
        script_path: Path,
        params: dict[str, Any],
        env: dict[str, str],
        use_system_python: bool = False,
        timeout: int | None = None,
        execution_id: str | None = None,
        cwd: str | None = None,
        view: "isolation.View | None" = None,
    ) -> dict[str, Any]:
        """
        Execute Python Recipe

        By default, uses `uv run` to execute the script, supporting PEP 723 inline dependency declarations.
        If use_system_python=True, uses system Python (for scripts depending on system packages like dbus)

        Args:
            recipe_name: Recipe name
            script_path: Python script path
            params: Input parameters
            env: Resolved environment variables
            use_system_python: Whether to use system Python
            timeout: Timeout in seconds
            execution_id: Execution ID for process tracking

        Returns:
            Execution result JSON

        Raises:
            RecipeExecutionError: Execution failed
        """
        params_json = json.dumps(params)
        # 参数大了就改走标准输入，命令行只留一个 ``-``（见 ARGV_PARAMS_LIMIT）。
        stdin_text: str | None = None
        params_arg = params_json
        if len(params_json.encode("utf-8")) > ARGV_PARAMS_LIMIT:
            stdin_text, params_arg = params_json, PARAMS_FROM_STDIN

        # Force UTF-8 stdio in child Python so recipes printing 中文/UTF-8 to
        # stderr don't crash on Windows consoles whose default encoding is
        # cp936/cp932/etc. Applies to both system-python and uv-run paths.
        env["PYTHONIOENCODING"] = "utf-8"

        if use_system_python:
            # Use system Python (for scripts depending on system packages like dbus)
            # Must clear VIRTUAL_ENV to avoid inheriting uv's virtual environment
            if platform.system() == "Windows":
                # Windows: use current Python interpreter
                python_path = sys.executable
            else:
                # Unix: prefer system Python
                python_path = shutil.which('python3') or '/usr/bin/python3'
            cmd = [python_path, str(script_path), params_arg]
            # Create environment without virtual environment variables
            clean_env = {k: v for k, v in env.items() if k not in ('VIRTUAL_ENV', 'PYTHONHOME')}
            env = clean_env
        else:
            # Build command: uv run <script_path> <params_json>
            # uv will automatically handle PEP 723 inline dependencies (# /// script ... # ///)
            cmd = ['uv', 'run', str(script_path), params_arg]

        cmd = self._confine(cmd, view, cwd=cwd, recipe_name=recipe_name,
                            runtime='python', execution_id=execution_id)

        try:
            result = self._run_subprocess(execution_id, cmd, env, timeout=timeout, cwd=cwd, stdin_text=stdin_text) if execution_id else subprocess.run(
                cmd, capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=timeout, check=False, env=env,
                cwd=cwd, input=stdin_text,
                **get_windows_subprocess_kwargs(),
            )

            if result.returncode != 0:
                raise RecipeExecutionError(
                    recipe_name=recipe_name,
                    runtime='python',
                    exit_code=result.returncode,
                    stdout=result.stdout,
                    stderr=result.stderr,
                    detail=self._recipe_failure_reason(result.stdout, result.stderr),
                )

            # Check output size (10MB limit)
            if len(result.stdout) > 10 * 1024 * 1024:  # 10MB
                raise RecipeExecutionError(
                    recipe_name=recipe_name,
                    runtime='python',
                    exit_code=-1,
                    stderr=f"Recipe output too large: {len(result.stdout) / 1024 / 1024:.2f}MB (limit: 10MB)"
                )

            # Parse JSON output
            try:
                data = _unwrap(result.stdout)
            except json.JSONDecodeError as e:
                raise RecipeExecutionError(
                    recipe_name=recipe_name,
                    runtime='python',
                    exit_code=-1,
                    stderr=f"JSON parsing failed: {e}\nOutput: {result.stdout}"
                ) from e

            return {"data": data, "stderr": result.stderr}

        except subprocess.TimeoutExpired as e:
            raise RecipeExecutionError(
                recipe_name=recipe_name,
                runtime='python',
                exit_code=-1,
                stderr=f"Execution timeout ({timeout}s)" if timeout else "Execution timeout"
            ) from e

    def _run_shell(
        self,
        recipe_name: str,
        script_path: Path,
        params: dict[str, Any],
        env: dict[str, str],
        timeout: int | None = None,
        execution_id: str | None = None,
        cwd: str | None = None,
        view: "isolation.View | None" = None,
    ) -> dict[str, Any]:
        """
        Execute Shell Recipe

        Args:
            recipe_name: Recipe name
            script_path: Shell script path
            params: Input parameters
            env: Resolved environment variables
            timeout: Timeout in seconds
            execution_id: Execution ID for process tracking

        Returns:
            Execution result JSON

        Raises:
            RecipeExecutionError: Execution failed
        """
        # Check execution permissions (Unix systems only, Windows does not use Unix permission mode)
        if platform.system() != "Windows" and not script_path.stat().st_mode & 0o100:
            raise RecipeExecutionError(
                recipe_name=recipe_name,
                runtime='shell',
                exit_code=-1,
                stderr=f"Script does not have execute permission: {script_path}"
            )

        # Build command: <script_path> <params_json>
        params_json = json.dumps(params)
        cmd = self._confine([str(script_path), params_json], view, cwd=cwd,
                            recipe_name=recipe_name, runtime='shell',
                            execution_id=execution_id)

        try:
            result = self._run_subprocess(execution_id, cmd, env, timeout=timeout, cwd=cwd) if execution_id else subprocess.run(
                cmd, capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=timeout, check=False, env=env,
                cwd=cwd,
                **get_windows_subprocess_kwargs(),
            )

            if result.returncode != 0:
                raise RecipeExecutionError(
                    recipe_name=recipe_name,
                    runtime='shell',
                    exit_code=result.returncode,
                    stdout=result.stdout,
                    stderr=result.stderr
                )

            # Check output size (10MB limit)
            if len(result.stdout) > 10 * 1024 * 1024:  # 10MB
                raise RecipeExecutionError(
                    recipe_name=recipe_name,
                    runtime='shell',
                    exit_code=-1,
                    stderr=f"Recipe output too large: {len(result.stdout) / 1024 / 1024:.2f}MB (limit: 10MB)"
                )

            # Parse JSON output
            try:
                data = _unwrap(result.stdout)
            except json.JSONDecodeError as e:
                raise RecipeExecutionError(
                    recipe_name=recipe_name,
                    runtime='shell',
                    exit_code=-1,
                    stderr=f"JSON parsing failed: {e}\nOutput: {result.stdout}"
                ) from e

            return {"data": data, "stderr": result.stderr}

        except subprocess.TimeoutExpired as e:
            raise RecipeExecutionError(
                recipe_name=recipe_name,
                runtime='shell',
                exit_code=-1,
                stderr=f"Execution timeout ({timeout}s)" if timeout else "Execution timeout"
            ) from e


def _extract_mode_name(params: dict[str, Any] | None) -> str | None:
    if not isinstance(params, dict):
        return None
    raw = params.get("mode")
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return None


def _extract_slot_name(
    params: dict[str, Any] | None,
    ctx: "context.InvocationContext | None",
) -> str:
    if ctx is not None and ctx.is_visitor and ctx.slot:
        return "default"
    if isinstance(params, dict):
        for key in ("slot", "key"):
            raw = params.get(key)
            if isinstance(raw, str) and raw.strip():
                return raw.strip()
    if ctx is not None and ctx.slot:
        return ctx.slot
    return "default"


def _extract_resource_id(params: dict[str, Any] | None, data: Any) -> str | None:
    for container in (data, params):
        if not isinstance(container, dict):
            continue
        for key in ("resource_id", "doc_id", "id"):
            val = container.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    return None


def _is_readonly_recipe_mode(recipe: Any, params: dict[str, Any] | None) -> bool:
    """判定本次配方调用是否为只读模式：@export 标记的方法按契约只读，不触发写回变更广播。"""
    if isinstance(params, dict) and params.get("readonly") is True:
        return True
    mode = _extract_mode_name(params)
    script = getattr(recipe, "script_path", None)
    if not script:
        return False
    try:
        from frago.recipes.contract import read_source

        src = Path(script).read_text(encoding="utf-8", errors="ignore")
        surface = read_source(src)
        if surface is None:
            return False
        effective_mode = mode or surface.default
        if effective_mode and effective_mode in surface.exports:
            return True
    except Exception:
        return False
    return False


def _notify_recipe_state_changed(
    *,
    recipe_name: str,
    slot: str = "default",
    mode: str | None = None,
    execution_id: str | None = None,
    source_session_id: str | None = None,
    resource_id: str | None = None,
    bus_url: str | None = None,
    bus_token: str | None = None,
) -> None:
    """异步非阻塞上报配方状态变更至本机总线 /api/bus/recipe-changed，失败静默降级绝不阻断执行。"""
    base_url = (bus_url or _bus_url() or "").rstrip("/")
    if not base_url:
        return
    token = bus_token if bus_token is not None else _bus_token()
    payload: dict[str, Any] = {
        "recipe": recipe_name,
        "slot": slot or "default",
    }
    if mode:
        payload["mode"] = mode
    if execution_id:
        payload["execution_id"] = execution_id
    if source_session_id:
        payload["source_session_id"] = source_session_id
    if resource_id:
        payload["resource_id"] = resource_id

    def _post() -> None:
        import urllib.request

        try:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            req = urllib.request.Request(
                f"{base_url}/api/bus/recipe-changed",
                data=body,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            if token:
                req.add_header("X-Frago-Token", token)
                req.add_header("Authorization", f"Bearer {token}")
            if execution_id:
                req.add_header("X-Frago-Execution", execution_id)
            if source_session_id:
                req.add_header("X-Frago-Session-Id", source_session_id)
            with urllib.request.urlopen(req, timeout=1.5) as resp:
                resp.read()
        except Exception as err:
            logger.debug("recipe-changed notify ignored for %s: %s", recipe_name, err)

    t = threading.Thread(target=_post, name=f"recipe-changed-{recipe_name}", daemon=True)
    t.start()
