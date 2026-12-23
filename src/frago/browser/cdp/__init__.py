"""
CDP module - Chrome DevTools Protocol wrapper

Provides Python interface for browser automation control.
Uses PEP 562 lazy attribute loading so importing lightweight submodules
(such as ``exceptions`` or ``landing``) does not eagerly pull in HTTP/WebSocket stacks.
"""

from __future__ import annotations

from typing import Any

__all__ = [
    "CDPClient",
    "CDPSession",
    "CDPConfig",
    "CDPError",
    "ConnectionError",
    "TimeoutError",
]

_EXPORTS: dict[str, tuple[str, str]] = {
    "CDPClient": ("frago.browser.cdp.client", "CDPClient"),
    "CDPSession": ("frago.browser.cdp.session", "CDPSession"),
    "CDPConfig": ("frago.browser.cdp.config", "CDPConfig"),
    "CDPError": ("frago.browser.cdp.exceptions", "CDPError"),
    "ConnectionError": ("frago.browser.cdp.exceptions", "ConnectionError"),
    "TimeoutError": ("frago.browser.cdp.exceptions", "TimeoutError"),
}


def __getattr__(name: str) -> Any:
    spec = _EXPORTS.get(name)
    if spec is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    import importlib

    mod_path, attr = spec
    value = getattr(importlib.import_module(mod_path), attr)
    globals()[name] = value
    return value
