"""Native messaging host + daemon.

Two roles, chosen by CLI flag:

* ``frago extension daemon`` — long-running singleton. Listens on a unix
  socket at ``~/.frago/browser/extension.sock``. Multiplexes between two
  kinds of peers:
    - exactly one *extension peer* (the relay child of Chrome);
    - any number of *client peers* (CLI invocations that want to send
      commands to the extension).

* ``frago extension native-host`` — short-lived relay. Spawned by Chrome
  via the native messaging manifest. Reads stdio frames from Chrome, writes
  them to the daemon over uds, and pipes daemon → stdio back.

A request from a CLI client is routed to the extension with a fresh id;
the response is routed back to the originating client. Events pushed by
the extension (id=None) are broadcast to all client peers.
"""
from __future__ import annotations

import asyncio
import contextlib
import hmac
import json
import sys
import time
from pathlib import Path

from .protocol import (
    RPC_ERROR_CODES,
    encode_frame,
    read_frame_async,
    read_frame_sync,
)
from .transport import (
    configure_stdio_binary_mode,
    generate_auth_token,
    open_bridge_connection,
    resolve_transport_mode,
    start_bridge_server,
)

SOCK_PATH = Path.home() / ".frago" / "chrome" / "extension.sock"


# ═══════════════════════════ Daemon ═══════════════════════════════


class Daemon:
    """Singleton multiplexer between extension stdio relay and CLI clients."""

    HANDSHAKE_TIMEOUT_S: float = 5.0

    def __init__(
        self,
        *,
        auth_token: str | None = None,
        handshake_timeout: float = HANDSHAKE_TIMEOUT_S,
    ) -> None:
        self._auth_token = auth_token
        self._handshake_timeout = handshake_timeout
        self._extension_writer: asyncio.StreamWriter | None = None
        self._extension_ready = asyncio.Event()
        # pending[id_from_extension] = (client_writer, original_client_id)
        self._pending: dict[str, tuple[asyncio.StreamWriter, str | None]] = {}
        self._clients: set[asyncio.StreamWriter] = set()
        self._next_id = 0
        self._started_at: float = time.time()
        self._last_activity_at: float = self._started_at

    def _alloc_id(self) -> str:
        self._next_id += 1
        return f"d-{self._next_id}"

    async def handle_conn(self, reader: asyncio.StreamReader,
                          writer: asyncio.StreamWriter) -> None:
        # First frame must be a hello identifying the role (and auth token when required).
        if self._auth_token is not None and self._handshake_timeout > 0:
            try:
                hello = await asyncio.wait_for(
                    read_frame_async(reader),
                    timeout=self._handshake_timeout,
                )
            except TimeoutError:
                sys.stderr.write("[daemon] handshake timed out, closing connection\n")
                sys.stderr.flush()
                writer.close()
                with contextlib.suppress(Exception):
                    await writer.wait_closed()
                return
        else:
            hello = await read_frame_async(reader)
        if hello is None:
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()
            return
        if self._auth_token is not None:
            provided = hello.get("token")
            if not isinstance(provided, str) or not hmac.compare_digest(
                provided, self._auth_token
            ):
                sys.stderr.write("[daemon] rejected unauthorized peer connection\n")
                sys.stderr.flush()
                writer.close()
                with contextlib.suppress(Exception):
                    await writer.wait_closed()
                return
        role = hello.get("role")
        if role == "ping":
            writer.write(encode_frame({"ok": True}))
            await writer.drain()
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()
            return
        if role == "extension":
            await self._handle_extension(reader, writer)
        else:
            await self._handle_client(reader, writer)

    async def _handle_extension(self, reader: asyncio.StreamReader,
                                writer: asyncio.StreamWriter) -> None:
        if self._extension_writer is not None:
            # Silently drop. Writing an error frame back over the relay
            # would surface as a port message in the SW and trip its
            # onDisconnect cascade. The duplicate connection happens
            # naturally during MV3 SW lifecycle storms; tolerate it.
            sys.stderr.write("[daemon] duplicate extension conn, dropping silently\n")
            sys.stderr.flush()
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()
            return
        self._extension_writer = writer
        self._extension_ready.set()
        try:
            while True:
                msg = await read_frame_async(reader)
                if msg is None:
                    break
                await self._route_from_extension(msg)
        finally:
            self._extension_writer = None
            self._extension_ready.clear()
            with contextlib.suppress(Exception):
                writer.close()

    async def _handle_client(self, reader: asyncio.StreamReader,
                             writer: asyncio.StreamWriter) -> None:
        self._clients.add(writer)
        try:
            while True:
                msg = await read_frame_async(reader)
                if msg is None:
                    break
                await self._route_from_client(msg, writer)
        finally:
            self._clients.discard(writer)
            with contextlib.suppress(Exception):
                writer.close()

    async def _route_from_client(self, msg: dict,
                                 client: asyncio.StreamWriter) -> None:
        method = str(msg.get("method") or "").strip()
        if method == "system.activity":
            now = time.time()
            resp = {
                "jsonrpc": "2.0",
                "id": msg.get("id"),
                "result": {
                    "in_flight": len(self._pending),
                    "last_activity_at": self._last_activity_at,
                    "idle_secs": max(0.0, now - self._last_activity_at),
                    "extension_connected": self._extension_writer is not None,
                    "started_at": self._started_at,
                },
            }
            client.write(encode_frame(resp))
            await client.drain()
            return

        # Client → extension. Rewrite id for fan-in demux, record mapping.
        if self._extension_writer is None:
            err = {"jsonrpc": "2.0", "id": msg.get("id"),
                   "error": {"code": RPC_ERROR_CODES["EXTENSION_NOT_READY"],
                             "message": "extension not connected"}}
            client.write(encode_frame(err))
            await client.drain()
            return
        if method and method not in ("system.info", "system.activity"):
            self._last_activity_at = time.time()
        original_id = msg.get("id")
        daemon_id = self._alloc_id()
        out = dict(msg)
        out["id"] = daemon_id
        self._pending[daemon_id] = (client, original_id)
        self._extension_writer.write(encode_frame(out))
        await self._extension_writer.drain()

    async def _route_from_extension(self, msg: dict) -> None:
        mid = msg.get("id")
        if mid is None:
            # Event broadcast.
            frame = encode_frame(msg)
            dead: list = []
            for c in self._clients:
                try:
                    c.write(frame)
                    await c.drain()
                except Exception:
                    dead.append(c)
            for c in dead:
                self._clients.discard(c)
            return
        entry = self._pending.pop(mid, None)
        if entry is None:
            return
        client, original_id = entry
        out = dict(msg)
        out["id"] = original_id
        try:
            client.write(encode_frame(out))
            await client.drain()
        except Exception:
            pass


async def run_daemon(sock_path: Path = SOCK_PATH) -> None:
    mode = resolve_transport_mode()
    auth_token = generate_auth_token() if mode == "tcp" else None
    daemon = Daemon(auth_token=auth_token)
    handle = await start_bridge_server(
        daemon.handle_conn,
        sock_path,
        auth_token=auth_token,
        mode=mode,
    )
    sys.stderr.write(f"[frago-extension-daemon] listening on {handle.describe()}\n")
    sys.stderr.flush()
    try:
        async with handle.server:
            await handle.server.serve_forever()
    finally:
        handle.close_cleanup()


# ═══════════════════════════ Relay ═══════════════════════════════


def _read_stdio_frame() -> dict | None:
    return read_frame_sync(sys.stdin.buffer)


def _write_stdio_frame(obj: dict) -> None:
    sys.stdout.buffer.write(encode_frame(obj))
    sys.stdout.buffer.flush()


async def run_relay(sock_path: Path = SOCK_PATH) -> None:
    """Relay Chrome native-messaging stdio ↔ extension daemon transport."""
    configure_stdio_binary_mode()
    try:
        reader, writer = await open_bridge_connection(sock_path, role="extension")
    except Exception as e:
        sys.stderr.write(f"[relay] cannot connect daemon at {sock_path}: {e!r}\n")
        sys.stderr.flush()
        raise

    loop = asyncio.get_running_loop()

    async def stdio_to_daemon() -> None:
        while True:
            msg = await loop.run_in_executor(None, _read_stdio_frame)
            if msg is None:
                writer.close()
                return
            writer.write(encode_frame(msg))
            await writer.drain()

    async def daemon_to_stdio() -> None:
        while True:
            msg = await read_frame_async(reader)
            if msg is None:
                return
            await loop.run_in_executor(None, _write_stdio_frame, msg)

    await asyncio.gather(stdio_to_daemon(), daemon_to_stdio(),
                         return_exceptions=True)


# ═══════════════════════════ Client ═══════════════════════════════


class DaemonClient:
    """Sync-ish client for CLI-side use. One client per process is fine."""

    def __init__(self, sock_path: Path = SOCK_PATH) -> None:
        self.sock_path = sock_path
        self._loop: asyncio.AbstractEventLoop | None = None
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._next_id = 0

    async def _connect(self) -> None:
        self._reader, self._writer = await open_bridge_connection(
            self.sock_path,
            role="client",
        )

    async def call_async(self, method: str, params: dict,
                         timeout: float = 30.0) -> dict:
        if self._writer is None:
            await self._connect()
        assert self._writer is not None and self._reader is not None
        self._next_id += 1
        mid = f"c-{self._next_id}"
        req = {"jsonrpc": "2.0", "id": mid,
               "method": method, "params": params}
        self._writer.write(encode_frame(req))
        await self._writer.drain()
        while True:
            msg = await asyncio.wait_for(read_frame_async(self._reader),
                                         timeout=timeout)
            if msg is None:
                raise RuntimeError("daemon closed connection")
            if msg.get("id") == mid:
                return msg
            # else: event or stale; ignore.

    def call(self, method: str, params: dict,
             timeout: float = 30.0) -> dict:
        async def _once():
            try:
                return await self.call_async(method, params, timeout)
            finally:
                if self._writer is not None:
                    self._writer.close()
                    with contextlib.suppress(Exception):
                        await self._writer.wait_closed()
                    self._writer = None
                    self._reader = None
        return asyncio.run(_once())

    async def close_async(self) -> None:
        if self._writer is not None:
            self._writer.close()
            self._writer = None
            self._reader = None

    def close(self) -> None:
        # call() already closes the writer in its own loop; this is a no-op.
        self._writer = None
        self._reader = None


# ═══════════════════════ Manifest installer ═══════════════════════════


HOST_NAME = "com.frago.bridge"

# Stable extension ID derived from the RSA pubkey pinned in
# src/frago/_resources/extension_bundle/manifest.json. See scripts/generate_extension_id.py
# and src/frago/_resources/extension_bundle/keys/README.md.
STABLE_EXTENSION_ID = "eajjhcepifleiifebabkjmhampcephfp"


def manifest_dict(executable: str, allowed_origins: list[str]) -> dict:
    return {
        "name": HOST_NAME,
        "description": "frago native messaging bridge",
        "path": executable,
        "type": "stdio",
        "allowed_origins": allowed_origins,
    }


# Per-brand native-messaging manifest roots. Each entry is the path
# *up to but not including* the trailing ``NativeMessagingHosts``
# segment — Chromium derives the manifest dir as ``<user-data-dir>/
# NativeMessagingHosts/`` where ``<user-data-dir>`` defaults to these
# brand-specific locations. With ``--user-data-dir=<custom>`` overridden
# (frago's normal mode), the manifest follows the override, not these
# defaults — see install_manifest's ``target_dir`` argument.
_MANIFEST_ROOTS_LINUX = {
    "edge":          "~/.config/microsoft-edge",
    "edge-beta":     "~/.config/microsoft-edge-beta",
    "edge-dev":      "~/.config/microsoft-edge-dev",
    "chromium":      "~/.config/chromium",
    "chrome":        "~/.config/google-chrome",
    "chrome-beta":   "~/.config/google-chrome-beta",
    "chrome-dev":    "~/.config/google-chrome-dev",
    "chrome-canary": "~/.config/google-chrome-unstable",
    "brave":         "~/.config/BraveSoftware/Brave-Browser",
    "vivaldi":       "~/.config/vivaldi",
    # frago-owned browser → frago-owned profile (see extension.cft_root)
    "cft":           "~/.frago/profiles/cft/extension",
}

_MANIFEST_ROOTS_MACOS = {
    "edge":          "~/Library/Application Support/Microsoft Edge",
    "edge-beta":     "~/Library/Application Support/Microsoft Edge Beta",
    "edge-dev":      "~/Library/Application Support/Microsoft Edge Dev",
    "chromium":      "~/Library/Application Support/Chromium",
    "chrome":        "~/Library/Application Support/Google/Chrome",
    "chrome-beta":   "~/Library/Application Support/Google/Chrome Beta",
    "chrome-dev":    "~/Library/Application Support/Google/Chrome Dev",
    "chrome-canary": "~/Library/Application Support/Google/Chrome Canary",
    "brave":         "~/Library/Application Support/BraveSoftware/Brave-Browser",
    "vivaldi":       "~/Library/Application Support/Vivaldi",
    # frago-owned browser → frago-owned profile (see extension.cft_root)
    "cft":           "~/.frago/profiles/cft/extension",
}


_MANIFEST_ROOTS_WINDOWS = {
    "edge":          "~/.frago/chrome/manifests/edge",
    "edge-beta":     "~/.frago/chrome/manifests/edge-beta",
    "edge-dev":      "~/.frago/chrome/manifests/edge-dev",
    "chromium":      "~/.frago/chrome/manifests/chromium",
    "chrome":        "~/.frago/chrome/manifests/chrome",
    "chrome-beta":   "~/.frago/chrome/manifests/chrome-beta",
    "chrome-dev":    "~/.frago/chrome/manifests/chrome-dev",
    "chrome-canary": "~/.frago/chrome/manifests/chrome-canary",
    "brave":         "~/.frago/chrome/manifests/brave",
    "vivaldi":       "~/.frago/chrome/manifests/vivaldi",
    "cft":           "~/.frago/profiles/cft/extension",
}

# Windows Chromium-class browsers discover native messaging hosts via HKCU
# registry keys whose default REG_SZ value points to com.frago.bridge.json.
# Chrome for Testing shares Chrome/Chromium lookup paths on Windows.
_WINDOWS_REGISTRY_SUBKEYS: dict[str, tuple[str, ...]] = {
    "cft": (
        rf"Software\Google\Chrome\NativeMessagingHosts\{HOST_NAME}",
        rf"Software\Chromium\NativeMessagingHosts\{HOST_NAME}",
    ),
    "chrome": (rf"Software\Google\Chrome\NativeMessagingHosts\{HOST_NAME}",),
    "chrome-beta": (rf"Software\Google\Chrome\NativeMessagingHosts\{HOST_NAME}",),
    "chrome-dev": (rf"Software\Google\Chrome\NativeMessagingHosts\{HOST_NAME}",),
    "chrome-canary": (rf"Software\Google\Chrome\NativeMessagingHosts\{HOST_NAME}",),
    "chromium": (rf"Software\Chromium\NativeMessagingHosts\{HOST_NAME}",),
    "edge": (
        rf"Software\Microsoft\Edge\NativeMessagingHosts\{HOST_NAME}",
        rf"Software\Google\Chrome\NativeMessagingHosts\{HOST_NAME}",
    ),
    "edge-beta": (
        rf"Software\Microsoft\Edge\NativeMessagingHosts\{HOST_NAME}",
        rf"Software\Google\Chrome\NativeMessagingHosts\{HOST_NAME}",
    ),
    "edge-dev": (
        rf"Software\Microsoft\Edge\NativeMessagingHosts\{HOST_NAME}",
        rf"Software\Google\Chrome\NativeMessagingHosts\{HOST_NAME}",
    ),
    "brave": (
        rf"Software\BraveSoftware\Brave-Browser\NativeMessagingHosts\{HOST_NAME}",
        rf"Software\Google\Chrome\NativeMessagingHosts\{HOST_NAME}",
    ),
    "vivaldi": (
        rf"Software\Vivaldi\NativeMessagingHosts\{HOST_NAME}",
        rf"Software\Google\Chrome\NativeMessagingHosts\{HOST_NAME}",
    ),
}


def _is_windows() -> bool:
    import platform as _pl

    return sys.platform == "win32" or _pl.system() == "Windows"


def _register_windows_native_host(manifest_path: Path, brand: str = "cft") -> list[str]:
    """Register ``manifest_path`` under HKCU NativeMessagingHosts on Windows."""
    import winreg  # type: ignore[import-not-found]

    subkeys = _WINDOWS_REGISTRY_SUBKEYS.get(
        brand,
        (
            rf"Software\Google\Chrome\NativeMessagingHosts\{HOST_NAME}",
            rf"Software\Chromium\NativeMessagingHosts\{HOST_NAME}",
        ),
    )
    resolved = str(manifest_path.resolve())
    written: list[str] = []
    for subkey in subkeys:
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, subkey) as key:
            winreg.SetValueEx(key, "", 0, winreg.REG_SZ, resolved)
        written.append(f"HKCU\\{subkey}")
    return written


def default_manifest_dir(brand: str = "edge") -> Path:
    """Per-user native-messaging manifest dir for a Chromium brand.

    Returns ``<brand-default-profile-root>/NativeMessagingHosts/`` on Linux and
    macOS, and a stable per-user directory under ``~/.frago/`` on Windows
    (where :func:`install_manifest` additionally registers the JSON path under
    ``HKCU\\Software\\...\\NativeMessagingHosts\\com.frago.bridge``).

    For frago's isolated-profile model the caller passes
    ``--user-data-dir`` to the browser and should write the manifest
    into ``<udd>/NativeMessagingHosts/`` instead — see
    :func:`install_manifest`'s ``target_dir`` argument.
    """
    import platform as _pl

    if _is_windows():
        roots = _MANIFEST_ROOTS_WINDOWS
    else:
        system = _pl.system()
        if system == "Linux":
            roots = _MANIFEST_ROOTS_LINUX
        elif system == "Darwin":
            roots = _MANIFEST_ROOTS_MACOS
        else:
            raise NotImplementedError(f"unsupported OS: {system}")
    if brand not in roots:
        raise ValueError(
            f"unknown browser brand: {brand!r}; known: {sorted(roots)}"
        )
    return Path(roots[brand]).expanduser() / "NativeMessagingHosts"


def chrome_manifest_dir() -> Path:
    """[deprecated] Returns Chrome Stable's manifest dir on Linux.

    Kept for backward compatibility. New code should use
    :func:`default_manifest_dir` with an explicit brand argument.
    """
    return default_manifest_dir("chrome")


def install_manifest(executable: str,
                     extension_id: str = STABLE_EXTENSION_ID,
                     target_dir: Path | None = None,
                     brand: str = "edge") -> Path:
    """Write the native-messaging host manifest (and register HKCU on Windows).

    Args:
        executable: Absolute path to the host launcher (the script Chrome
            will spawn when the extension calls connectNative).
        extension_id: Pinned extension ID; only this extension is allowed
            to connect to the host.
        target_dir: Where to drop ``com.frago.bridge.json``. If None,
            falls back to ``default_manifest_dir(brand)`` — pass an
            explicit ``<udd>/NativeMessagingHosts/`` when running with
            ``--user-data-dir`` overridden (frago's normal mode).
        brand: Browser brand for the default-dir and Windows registry lookup.
            See :func:`default_manifest_dir`.

    Returns the absolute path of the written manifest file.
    """
    if target_dir is None:
        target_dir = default_manifest_dir(brand)
    target_dir.mkdir(parents=True, exist_ok=True)
    allowed = [f"chrome-extension://{extension_id}/"]
    path = target_dir / f"{HOST_NAME}.json"
    path.write_text(
        json.dumps(manifest_dict(executable, allowed), indent=2),
        encoding="utf-8",
    )
    if _is_windows():
        _register_windows_native_host(path, brand=brand)
    return path
