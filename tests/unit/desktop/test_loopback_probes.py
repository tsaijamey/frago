"""Loopback desktop health and discovery must not depend on system proxies."""
from __future__ import annotations

import asyncio
import json
import threading
import urllib.error
import urllib.request
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from frago.desktop import aos, broker, registry, stage


@contextmanager
def _server(status, payload):
    calls = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802 -- BaseHTTPRequestHandler callback
            calls.append(self.path)
            body = json.dumps(payload(self.path)).encode()
            self.send_response(status)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            yield server.server_port, calls
        finally:
            server.shutdown()
            worker.join(timeout=5)


def _payload(path):
    if path == "/json/version":
        return {"webSocketDebuggerUrl": "ws://127.0.0.1/fake"}
    if path == "/json/list":
        return [{"id": "page1", "type": "page", "url": "about:blank"}]
    return {"ok": True}


@pytest.fixture
def proxied_loopback(monkeypatch, request):
    with _server(502, lambda _path: {}) as (proxy_port, proxy_calls):
        monkeypatch.setenv("http_proxy", f"http://127.0.0.1:{proxy_port}")
        monkeypatch.setenv("no_proxy", "")
        monkeypatch.delenv("NO_PROXY", raising=False)
        monkeypatch.setattr(urllib.request, "_opener", None)
        with _server(getattr(request, "param", 200), _payload) as (port, calls):
            # Prove an ordinary environment-aware opener actually takes the bad proxy.
            with pytest.raises(urllib.error.HTTPError) as exc:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/status", timeout=1)
            assert exc.value.code == 502
            assert len(proxy_calls) == 1 and calls == []
            yield port, calls, proxy_calls


@pytest.mark.parametrize("probe, path, expected", [
    (stage._port_alive, "/status", True),
    (registry._port_alive, "/status", True),
    (broker._broker_alive, "/status", True),
    (broker._cdp_answering, "/json/version", True),
    (aos._cdp_answering, "/json/version", True),
    (stage._fetch_status, "/status", {"ok": True}),
    (lambda port: aos.get_status({"port": port}), "/status", {"ok": True}),
    (lambda port: asyncio.run(broker._list_pages(port)), "/json/list", _payload("/json/list")),
    (lambda port: asyncio.run(broker._browser_ws(port)), "/json/version", "ws://127.0.0.1/fake"),
])
def test_desktop_local_reads_ignore_proxy(proxied_loopback, probe, path, expected):
    port, calls, proxy_calls = proxied_loopback
    assert probe(port) == expected
    assert calls == [path]
    assert len(proxy_calls) == 1



@pytest.mark.parametrize("proxied_loopback", [503], indirect=True)
def test_desktop_health_still_rejects_unhealthy_local_endpoint(proxied_loopback):
    port, calls, proxy_calls = proxied_loopback
    assert stage._port_alive(port) is False
    assert registry._port_alive(port) is False
    assert broker._broker_alive(port) is False
    assert broker._cdp_answering(port) is False
    assert aos._cdp_answering(port) is False
    assert stage._fetch_status(port) is None
    assert calls == ["/status", "/status", "/status", "/json/version", "/json/version", "/status"]
    assert len(proxy_calls) == 1
