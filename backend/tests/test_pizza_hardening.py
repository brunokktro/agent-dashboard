"""Pizza proxy hardening: the bearer never leaves, streams never outlive the browser.

The sidecar here routes on the percent-DECODED path, the way a real router does
(Hono's ``getPath`` decodes). Every attack is paired with a control on the same
app instance, so a pass means "refused because of the rule", never "nothing ran".
"""

from __future__ import annotations

import json
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote

import pytest

from dashboard import pizza
from dashboard.config import get_settings
from dashboard.main import create_app

from .conftest import direct_client

TOKEN = "SIDECAR-BEARER-must-stay-server-side-0123456789"
UI = "/api/pizza/ui/"


def _config_body(token: str = TOKEN) -> bytes:
    config = json.dumps({"apiBase": "/", "apiToken": token})
    return f"window.__PIZZA_CONFIG__ = {config};\n".encode()


class _DecodingSidecar(BaseHTTPRequestHandler):
    """Routes on the decoded path; serves its config (bearer included) to anyone."""

    protocol_version = "HTTP/1.1"
    seen: list[str] = []

    def log_message(self, *args):
        pass

    def _send(self, status: int, body: bytes, ctype: str, extra: dict | None = None):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _handle(self):
        length = int(self.headers.get("content-length") or 0)
        if length:
            self.rfile.read(length)
        raw = self.path.split("?", 1)[0]
        type(self).seen.append(raw)
        path = unquote(raw)
        if path == "/pizza-config.js":
            return self._send(200, _config_body(), "text/javascript; charset=utf-8")
        if path == "/echo-token":           # a sidecar bug that reflects its own bearer
            return self._send(200, json.dumps({"debug": TOKEN}).encode(), "application/json")
        if path == "/header-token":
            return self._send(200, b"{}", "application/json", {"ETag": f'"{TOKEN}"'})
        if path == "/feed.xml":
            return self._send(200, b"<?xml version='1.0'?><rss/>", "application/rss+xml")
        if path == "/doc.xml":
            return self._send(200, b"<?xml version='1.0'?><x/>", "text/xml")
        if path == "/style.xsl":
            return self._send(200, b"<xsl:stylesheet/>", "application/xslt+xml")
        if path == "/attachments/icon.svg":
            return self._send(200, b"<svg onload='alert(1)'/>", "image/svg+xml")
        if path == "/assets/logo.svg":
            return self._send(200, b"<svg/>", "image/svg+xml")
        if path == "/plain":
            return self._send(200, b'{"ok":true}', "application/json")
        return self._send(404, b"{}", "application/json")

    do_GET = do_HEAD = do_POST = do_PUT = do_DELETE = _handle


@pytest.fixture()
def decoding_sidecar(monkeypatch):
    _DecodingSidecar.seen = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), _DecodingSidecar)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("DASHBOARD_PIZZA_URL", f"http://127.0.0.1:{server.server_port}")
    pizza._reset_token_cache()
    yield _DecodingSidecar
    server.shutdown()
    server.server_close()
    pizza._reset_token_cache()


@pytest.fixture()
def hclient(ecosystem, decoding_sidecar):
    app = create_app()
    app.dependency_overrides[get_settings] = lambda: ecosystem
    return direct_client(app)


ENCODED_CONFIG = ["%70izza-config.js", "pizza%2Dconfig.js", "pizza-config%2ejs",
                  "%70%69%7a%7a%61-config.js", "pizza-config.j%73"]


# ── B1: the reserved config path is matched on the decoded tail ──────────────
@pytest.mark.parametrize("tail", ENCODED_CONFIG)
def test_encoded_config_spelling_is_synthesized_never_relayed(hclient, decoding_sidecar, tail):
    # control: the upstream really serves the bearer on the decoded path
    assert unquote(tail) == "pizza-config.js"
    before = list(decoding_sidecar.seen)
    r = hclient.get(UI + tail)
    assert r.status_code == 200
    assert TOKEN not in r.text and "apiToken" not in r.text
    assert '"apiBase"' in r.text
    # the request never went upstream as a config read (only the server-side token fetch)
    relayed = [p for p in decoding_sidecar.seen[len(before):] if p != "/pizza-config.js"]
    assert relayed == []


@pytest.mark.parametrize("tail", ENCODED_CONFIG)
def test_writes_to_any_config_spelling_are_refused(hclient, tail):
    r = hclient.post(UI + tail, content=b"{}")
    assert r.status_code == 405
    assert TOKEN not in r.text


def test_canonical_tail_decodes_exactly_once():
    assert pizza.canonical_tail(UI + "%70izza-config.js") == "pizza-config.js"
    assert pizza.canonical_tail(UI + "%2570izza-config.js") is None   # double encoding
    assert pizza.canonical_tail(UI + "threads/t%201") == "threads/t 1"


def test_reflected_bearer_in_any_body_fails_closed(hclient):
    assert hclient.get(UI + "plain").status_code == 200     # control
    r = hclient.get(UI + "echo-token")
    assert r.status_code == 502
    assert TOKEN not in r.text


def test_bearer_in_a_relayed_header_fails_closed(hclient):
    r = hclient.get(UI + "header-token")
    assert r.status_code == 502
    assert all(TOKEN not in v for v in r.headers.values())


def test_mutation_raw_matching_would_leak(hclient, monkeypatch):
    """Negative control: with policy decided on the raw spelling and no body
    check, the same request leaks - so the tests above test the fix."""
    monkeypatch.setattr(pizza, "canonical_tail",
                        lambda raw: raw[len(UI):] if raw.startswith(UI) else None)
    monkeypatch.setattr(pizza, "_token_forms", lambda token: ())
    r = hclient.get(UI + "%70izza-config.js")
    assert TOKEN in r.text


# ── N6: XML of every flavour is a download ───────────────────────────────────
@pytest.mark.parametrize("tail", ["feed.xml", "doc.xml", "style.xsl", "attachments/icon.svg"])
def test_xml_documents_are_not_renderable(hclient, tail):
    r = hclient.get(UI + tail)
    assert r.status_code == 200
    assert r.headers["content-type"] == "application/octet-stream"
    assert r.headers["content-disposition"] == "attachment"
    assert r.headers["content-security-policy"].startswith("sandbox")


def test_the_apps_own_svg_icon_stays_an_image(hclient):
    r = hclient.get(UI + "assets/logo.svg")
    assert r.headers["content-type"] == "image/svg+xml"
    assert "content-disposition" not in r.headers


# ── N2: event streams end with the browser ───────────────────────────────────
class _Streams:
    def __init__(self):
        self.lock = threading.Lock()
        self.open = 0
        self.total = 0


def _sse_sidecar(state: _Streams, mode: str = "chunked"):
    class SSE(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def do_GET(self):  # noqa: N802
            if unquote(self.path) == "/pizza-config.js":
                body = _config_body()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if mode == "garbage-status":
                self.wfile.write(b"NOT-HTTP garbage\r\n\r\n")
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            if mode == "close":
                self.send_header("Connection", "close")
            else:
                self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            if mode == "bad-chunk":
                self.wfile.write(b"zz\r\nnot a chunk\r\n")
                self.wfile.flush()
                return
            with state.lock:
                state.open += 1
                state.total += 1
            try:
                while True:
                    frame = b": hb\n\n"
                    if mode == "close":
                        self.wfile.write(frame)
                    else:
                        self.wfile.write(b"%x\r\n%s\r\n" % (len(frame), frame))
                    self.wfile.flush()
                    time.sleep(0.2)
            except OSError:
                pass
            finally:
                with state.lock:
                    state.open -= 1

    server = ThreadingHTTPServer(("127.0.0.1", 0), SSE)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


@pytest.fixture()
def live_dashboard(ecosystem, monkeypatch):
    """A real uvicorn server so disconnects are real TCP closes."""
    import uvicorn

    servers = []

    def start(mode: str = "chunked"):
        state = _Streams()
        up = _sse_sidecar(state, mode)
        monkeypatch.setenv("DASHBOARD_PIZZA_URL", f"http://127.0.0.1:{up.server_port}")
        pizza._reset_token_cache()
        app = create_app()
        app.dependency_overrides[get_settings] = lambda: ecosystem
        probe = socket.socket()
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
        probe.close()
        monkeypatch.setattr(ecosystem, "write_hosts", [f"127.0.0.1:{port}"], raising=False)
        srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
        threading.Thread(target=srv.run, daemon=True).start()
        deadline = time.time() + 10
        while not srv.started and time.time() < deadline:
            time.sleep(0.05)
        assert srv.started
        servers.append((srv, up))
        return port, state

    yield start
    for srv, up in servers:
        srv.should_exit = True
        up.shutdown()
        up.server_close()
    pizza._reset_token_cache()


def _get(port: int, path: str) -> socket.socket:
    c = socket.create_connection(("127.0.0.1", port), timeout=10)
    c.sendall(f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n\r\n".encode())
    return c


def _wait_for(pred, secs: float) -> bool:
    end = time.time() + secs
    while time.time() < end:
        if pred():
            return True
        time.sleep(0.1)
    return pred()


def test_45_disconnected_streams_release_every_upstream(live_dashboard):
    port, state = live_dashboard("chunked")
    clients = []
    for _ in range(45):
        c = _get(port, UI + "api/events")
        assert b"200" in c.recv(200).split(b"\r\n", 1)[0]
        clients.append(c)
    assert _wait_for(lambda: state.total == 45 and state.open == 45, 10)   # control: all live
    for c in clients:
        c.close()
    assert _wait_for(lambda: state.open == 0, 15), f"{state.open} upstream streams still open"


def test_connection_close_stream_is_relayed_and_released(live_dashboard):
    """Non-chunked ``Connection: close`` SSE: conn.sock is None after getresponse."""
    port, state = live_dashboard("close")
    c = _get(port, UI + "api/events")
    head = c.recv(400)
    assert head.startswith(b"HTTP/1.1 200"), head[:80]
    assert _wait_for(lambda: state.open == 1, 5)
    c.close()
    assert _wait_for(lambda: state.open == 0, 15)


@pytest.mark.parametrize("mode", ["garbage-status", "bad-chunk"])
def test_malformed_upstream_stream_is_controlled(live_dashboard, mode):
    port, _ = live_dashboard(mode)
    c = _get(port, UI + "api/events")
    c.settimeout(10)
    data = b""
    with pytest.raises(OSError):
        while True:
            chunk = c.recv(4096)
            if not chunk:
                raise OSError("eof")
            data += chunk
            if mode == "garbage-status" and b"\r\n\r\n" in data and b"}" in data:
                raise OSError("done")
    c.close()
    status = data.split(b"\r\n", 1)[0]
    assert b" 500 " not in status
    if mode == "garbage-status":
        assert b" 502 " in status
    # control: the dashboard still answers afterwards
    probe = _get(port, "/healthz")
    assert probe.recv(100).startswith(b"HTTP/1.1 200")
    probe.close()


# ── the response owns the upstream, started or not ───────────────────────────
class _BlockingUp:
    """An upstream whose reader blocks in ``read1`` until ``shutdown`` wakes it,
    like a socket recv. ``wakes=False`` models a reader shutdown cannot wake."""

    def __init__(self, wakes: bool = True) -> None:
        self.woken = threading.Event()
        self.wakes = wakes
        self.shut = threading.Event()
        self.closed = threading.Event()
        up = self

        class _Resp:
            fp = object()

            def isclosed(self) -> bool:
                return False

            def read1(self, _n: int) -> bytes:
                up.woken.wait(30)
                return b""

        self.resp = _Resp()
        self.sock = None

    def shutdown(self) -> None:
        self.shut.set()
        if self.wakes:
            self.woken.set()

    def close(self) -> None:
        self.closed.set()


def _call(response, send) -> None:
    import asyncio

    async def receive():
        await asyncio.sleep(3600)
        return {"type": "http.disconnect"}

    from starlette.requests import ClientDisconnect

    scope = {"type": "http", "asgi": {"spec_version": "2.4"}}
    with pytest.raises(ClientDisconnect):
        asyncio.run(response(scope, receive, send))


def test_disconnect_before_the_body_starts_still_releases_the_upstream():
    """Regression (Windows CI, 3.4.0): Starlette sends the status line before it
    first iterates the body. A browser gone at that instant left a generator that
    never started, so its ``finally`` never ran and the upstream stayed open."""
    up = _BlockingUp()
    stream = pizza._EventStream(up)
    started = []

    async def body():
        started.append(True)
        yield b": hb\n\n"

    async def send(message):
        raise OSError("browser gone")      # the status line itself fails

    _call(pizza._EventStreamResponse(stream, body()), send)
    assert started == []                    # control: the body never ran
    assert up.shut.is_set()
    assert up.closed.wait(5)                 # closed by the closer thread


def test_release_joins_the_reader_then_closes_and_never_blocks():
    import asyncio

    up = _BlockingUp()
    stream = pizza._EventStream(up)

    async def go():
        stream.start_reader(asyncio.get_running_loop(), asyncio.Queue())
        t0 = time.monotonic()
        closer = stream.release()
        assert time.monotonic() - t0 < 0.5          # the event loop is never held
        assert stream.release() is None              # idempotent
        return closer

    closer = asyncio.run(go())
    closer.join(5)
    assert not stream.reader.is_alive()               # the reader was joined
    assert up.closed.is_set()


def test_a_reader_shutdown_cannot_wake_is_bounded_and_not_closed_under_it(monkeypatch):
    import asyncio

    monkeypatch.setattr(pizza, "READER_JOIN_TIMEOUT", 0.3)
    up = _BlockingUp(wakes=False)
    stream = pizza._EventStream(up)

    async def go():
        stream.start_reader(asyncio.get_running_loop(), asyncio.Queue())
        return stream.release()

    closer = asyncio.run(go())
    closer.join(5)
    assert not closer.is_alive()                      # the join is bounded
    assert up.shut.is_set() and not up.closed.is_set()  # never closed under a live reader
    up.woken.set()
