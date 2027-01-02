"""Unit tests for FRAGO_TRUSTED_PROXIES forwarding into uvicorn.Config kwargs."""

from __future__ import annotations

import logging

import pytest

from frago.server.runner import _resolve_uvicorn_proxy_kwargs


def test_empty_trusted_proxies_returns_empty_kwargs_never_wildcard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FRAGO_TRUSTED_PROXIES", raising=False)
    monkeypatch.delenv("FORWARDED_ALLOW_IPS", raising=False)
    assert _resolve_uvicorn_proxy_kwargs() == {}

    monkeypatch.setenv("FRAGO_TRUSTED_PROXIES", "   ,  ")
    assert _resolve_uvicorn_proxy_kwargs() == {}


def test_valid_trusted_proxies_forwards_proxy_headers_and_ips(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FRAGO_TRUSTED_PROXIES", "172.17.0.1, 10.0.0.0/8")
    monkeypatch.delenv("FORWARDED_ALLOW_IPS", raising=False)
    kwargs = _resolve_uvicorn_proxy_kwargs()
    assert kwargs == {
        "proxy_headers": True,
        "forwarded_allow_ips": ["172.17.0.1", "10.0.0.0/8"],
    }


def test_invalid_entries_dropped_and_conflict_warns(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("FRAGO_TRUSTED_PROXIES", "172.17.0.1,not-an-ip,bad host")
    monkeypatch.setenv("FORWARDED_ALLOW_IPS", "127.0.0.1")
    with caplog.at_level(logging.WARNING):
        kwargs = _resolve_uvicorn_proxy_kwargs()
    assert kwargs == {
        "proxy_headers": True,
        "forwarded_allow_ips": ["172.17.0.1"],
    }
    assert any("ignoring invalid FRAGO_TRUSTED_PROXIES" in r.message for r in caplog.records)
    assert any("conflicts with FRAGO_TRUSTED_PROXIES" in r.message for r in caplog.records)
