"""Pizza Bot same-origin proxy against a REAL loopback HTTP server.

The fake sidecar is a ``ThreadingHTTPServer`` on 127.0.0.1 that records every
request it receives, so "the token was injected", "the cookie was dropped" and
"nothing left the configured upstream" are measured on what arrived, not on
what the proxy meant to send. Every refusal is paired with an acceptance.
"""

from __future__ import annotations

import hashlib
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from fastapi.testclient import TestClient

from dashboard import pizza
from dashboard.config import Settings, get_settings
from dashboard.main import create_app

from .conftest import BASE_URL, direct_client
from .test_request_gate import (
    KIROCREW_PROXY_AUTH,
    PROXY_BASE,
    SECRET,
    _gateway_headers,
    _signed,
)

TOKEN = "sidecar-bearer-" + "t" * 40
INDEX = """<!doctype html>
<html><head>
<link rel="icon" href="/favicon.ico" sizes="32x32" />
<link rel="apple-touch-icon" href="/apple-touch-icon.png" />
<script>
  (function () { document.documentElement.classList.add("dark") })();
</script>
<script type="module" crossorigin src="./assets/index-abc.js"></script>
<link rel="stylesheet" href="https://cdn.example/x.css">
</head><body><div id="root"></div><script src="/pizza-config.js"></script></body></html>
"""


class _Sidecar(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    seen: list[dict] = []
    config_body = f'window.__PIZZA_CONFIG__ = {json.dumps({"apiBase": "/", "apiToken": TOKEN})};\n'

    def log_message(self, *args):  # quiet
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
        body = self.rfile.read(length) if length else b""
        record = {"method": self.command, "path": self.path,
                  "headers": {k.lower(): v for k, v in self.headers.items()},
                  "sha": hashlib.sha256(body).hexdigest(), "len": len(body)}
        type(self).seen.append(record)
        path = self.path.split("?", 1)[0]
        if path == "/ping":
            return self._send(200, b'{"status":"Healthy"}', "application/json")
        if path == "/" and "text/html" in self.headers.get("accept", ""):
            return self._send(200, INDEX.encode(), "text/html; charset=utf-8",
                              {"ETag": '"v1"', "Set-Cookie": "sid=leak"})
        if path == "/":
            return self._send(200, b'{"service":"pizza-bot","protocolVersion":1,"apiVersion":"1"}',
                              "application/json")
        if path == "/pizza-config.js":
            return self._send(200, type(self).config_body.encode(), "text/javascript")
        if path == "/assets/index-abc.js":
            return self._send(200, b"console.log('pizza')", "text/javascript",
                              {"Access-Control-Allow-Origin": "*"})
        if path == "/redirect":
            return self._send(302, b"", "text/plain", {"Location": "http://example.com/"})
        if path == "/attachments/evil":
            return self._send(200, b"<script>alert(1)</script>", "text/html")
        if path == "/attachments/pic":
            return self._send(200, b"\x89PNG....", "image/png")
        if path == "/big":
            return self._send(200, b"x" * 4096, "application/json")
        if path == "/threads/events":
            payload = b"event: ready\ndata: {}\n\nevent: heartbeat\ndata: {}\n\n"
            return self._send(200, payload, "text/event-stream")
        # The echo never carries the injected bearer back: the proxy fails closed on it
        # (test_pizza_hardening), and a real sidecar does not reflect its own credential.
        echo = {**record, "headers": {k: v for k, v in record["headers"].items()
                                      if k != "authorization"}}
        return self._send(200, json.dumps(echo).encode(), "application/json")

    do_GET = do_HEAD = do_POST = do_PUT = do_PATCH = do_DELETE = _handle


@pytest.fixture()
def sidecar(monkeypatch):
    _Sidecar.seen = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Sidecar)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setenv("DASHBOARD_PIZZA_URL", f"http://127.0.0.1:{server.server_port}")
    pizza._reset_token_cache()
    yield _Sidecar
    server.shutdown()
    server.server_close()
    pizza._reset_token_cache()


def _app(settings: Settings):
    app = create_app()
    app.dependency_overrides[get_settings] = lambda: settings
    return app


@pytest.fixture()
def client(ecosystem, sidecar) -> TestClient:
    return direct_client(_app(ecosystem))


UI = "/api/pizza/ui/"


def _api_calls(sidecar) -> list[dict]:
    return [r for r in sidecar.seen if r["path"] != "/pizza-config.js"]


# ── status ───────────────────────────────────────────────────────────────────
def test_status_from_real_sidecar_exposes_ui_path_not_loopback(client, sidecar):
    body = client.get("/api/pizza/status").json()
    assert body["available"] is True
    assert body["ui_path"] == UI
    assert "web_url" not in body
    assert "127.0.0.1" not in json.dumps(body)


def test_status_unavailable_does_not_leak_the_loopback_url(ecosystem, monkeypatch):
    monkeypatch.setenv("DASHBOARD_PIZZA_URL", "http://127.0.0.1:9")   # discard port: refused
    body = direct_client(_app(ecosystem)).get("/api/pizza/status").json()
    assert body["available"] is False and body["detail"]
    assert "127.0.0.1:9" not in json.dumps(body)


# ── index, config, assets ────────────────────────────────────────────────────
def test_index_is_rewritten_relative_with_a_nonce_and_no_token(client, sidecar):
    r = client.get(UI, headers={"Accept": "text/html"})
    assert r.status_code == 200
    html = r.text
    assert 'href="./favicon.ico"' in html and 'href="./apple-touch-icon.png"' in html
    assert 'src="./pizza-config.js"' in html
    assert 'href="/' not in html and 'src="/' not in html
    csp = r.headers["content-security-policy"]
    nonce = csp.split("'nonce-", 1)[1].split("'", 1)[0]
    assert f'<script nonce="{nonce}">' in html               # the inline theme script
    assert f'<script nonce="{nonce}" type="module"' not in html  # external ones need none
    assert "'unsafe-inline'" not in csp.split("script-src", 1)[1].split(";", 1)[0]
    assert "frame-ancestors 'self'" in csp
    assert r.headers["x-content-type-options"] == "nosniff"
    assert "set-cookie" not in r.headers and "etag" not in r.headers
    assert TOKEN not in html
    # control: the sidecar really did get the bearer for this request
    assert sidecar.seen[-1]["headers"]["authorization"] == f"Bearer {TOKEN}"


def test_nonce_is_fresh_per_response(client):
    a = client.get(UI, headers={"Accept": "text/html"}).headers["content-security-policy"]
    b = client.get(UI, headers={"Accept": "text/html"}).headers["content-security-policy"]
    assert a != b


def test_browser_config_has_api_base_and_never_the_token(client, sidecar):
    r = client.get(UI + "pizza-config.js")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/javascript")
    assert r.headers["cache-control"] == "no-store"
    assert TOKEN not in r.text and "apiToken" not in r.text
    assert pizza.parse_config_token(r.text) is None
    assert json.loads(r.text.split("=", 1)[1].strip().rstrip(";")) == {"apiBase": "/api/pizza/ui"}
    # served locally: the upstream config (which holds the token) was not relayed
    assert all(rec["path"] != "/pizza-config.js" or rec["headers"].get("authorization") is None
               for rec in sidecar.seen)


def test_asset_is_relayed_without_upstream_cors(client):
    r = client.get(UI + "assets/index-abc.js")
    assert r.status_code == 200 and r.text == "console.log('pizza')"
    assert r.headers["content-type"].startswith("text/javascript")
    assert "access-control-allow-origin" not in r.headers


# ── bearer and credentials ───────────────────────────────────────────────────
def test_bearer_injected_and_browser_credentials_stripped(client, sidecar):
    r = client.get(UI + "threads?limit=5", headers={
        "Cookie": "mc_token=abc", "Authorization": "Bearer browser-token",
        "Referer": "http://localhost:7780/pizza", "X-KiroCrew-Capability": "cap",
        "X-Forwarded-For": "1.2.3.4", "Connection": "keep-alive, X-Secret-Hop",
        "X-Secret-Hop": "hop", "X-Trigger-Secret": "kept"})
    assert r.status_code == 200
    got = _api_calls(sidecar)[-1]
    assert got["path"] == "/threads?limit=5"
    h = got["headers"]
    assert h["authorization"] == f"Bearer {TOKEN}"
    for name in ("cookie", "origin", "referer", "x-kirocrew-capability", "x-forwarded-for",
                 "x-secret-hop"):
        assert name not in h, name
    assert h["x-trigger-secret"] == "kept"          # control: app headers still pass
    assert h["host"].startswith("127.0.0.1:")


def test_no_token_configured_sends_no_authorization(client, sidecar, monkeypatch):
    monkeypatch.setattr(sidecar, "config_body", 'window.__PIZZA_CONFIG__ = {"apiBase":"/"};\n')
    client.get(UI + "threads", headers={"Authorization": "Bearer browser-token"})
    assert "authorization" not in _api_calls(sidecar)[-1]["headers"]


@pytest.mark.parametrize("text", [
    'window.__PIZZA_CONFIG__ = {"apiToken":"ok-token"};',
    'window.__PIZZA_CONFIG__={"apiBase":"/","apiToken":"ok-token"}\n',
])
def test_config_parser_accepts_the_exact_assignment(text):
    assert pizza.parse_config_token(text) == "ok-token"


@pytest.mark.parametrize("text", [
    'alert(1); window.__PIZZA_CONFIG__ = {"apiToken":"x"};',
    'window.__PIZZA_CONFIG__ = {"apiToken":"x"}; alert(1)',
    'window.__OTHER__ = {"apiToken":"x"};',
    'window.__PIZZA_CONFIG__ = {"apiToken":"bad token"};',
    'window.__PIZZA_CONFIG__ = {"apiToken":"x\\r\\nX-Evil: 1"};',
    'window.__PIZZA_CONFIG__ = {"apiToken":7};',
    'window.__PIZZA_CONFIG__ = {"apiToken":"x"',
])
def test_config_parser_refuses_anything_else(text):
    assert pizza.parse_config_token(text) is None


def test_oversized_upstream_config_yields_no_token(client, sidecar, monkeypatch):
    big = f'window.__PIZZA_CONFIG__ = {json.dumps({"apiToken": TOKEN, "pad": "p" * 5000})};'
    monkeypatch.setattr(sidecar, "config_body", big)
    client.get(UI + "threads")
    assert "authorization" not in _api_calls(sidecar)[-1]["headers"]


# ── methods and bodies ───────────────────────────────────────────────────────
@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
def test_write_methods_and_body_preserved(client, sidecar, method):
    body = json.dumps({"title": "çafé", "n": 1}).encode()
    r = client.request(method, UI + "threads/t-1", content=body,
                       headers={"Content-Type": "application/json"})
    assert r.status_code == 200
    got = _api_calls(sidecar)[-1]
    assert got["method"] == method and got["path"] == "/threads/t-1"
    assert got["sha"] == hashlib.sha256(body).hexdigest() and got["len"] == len(body)
    assert got["headers"]["content-type"] == "application/json"


def test_head_has_no_body(client, sidecar):
    r = client.head(UI + "assets/index-abc.js")
    assert r.status_code == 200 and r.content == b""
    assert _api_calls(sidecar)[-1]["method"] == "HEAD"


def test_request_body_cap(client, sidecar, monkeypatch):
    monkeypatch.setattr(pizza, "MAX_REQUEST_BODY", 1024)
    before = len(_api_calls(sidecar))
    assert client.post(UI + "attachments", content=b"a" * 1025).status_code == 413
    assert len(_api_calls(sidecar)) == before
    assert client.post(UI + "attachments", content=b"a" * 1024).status_code == 200   # control


def test_response_body_cap(client, monkeypatch):
    assert client.get(UI + "big").status_code == 200                                # control
    monkeypatch.setattr(pizza, "MAX_RESPONSE_BODY", 1024)
    r = client.get(UI + "big")
    assert r.status_code == 502 and "x" * 100 not in r.text


def test_cross_origin_write_refused_by_the_gate(ecosystem, sidecar):
    c = TestClient(_app(ecosystem), base_url=BASE_URL, headers={"origin": "http://evil.example"})
    before = len(_api_calls(sidecar))
    assert c.post(UI + "threads", content=b"{}").status_code == 403
    assert len(_api_calls(sidecar)) == before
    # control: same request from our own origin goes through
    assert direct_client(_app(ecosystem)).post(UI + "threads", content=b"{}").status_code == 200


# ── paths, SSRF, redirects ───────────────────────────────────────────────────
BAD_TAILS = [
    "..", "../ping", "a/../../ping", "./ping", "a//b", "/ping", "%2e%2e/ping", "%2E%2e%2Fping",
    "a%2fb", "a%5cb", "a\\b", "%00", "a%00b", "%252e%252e/ping", "a%25b", "%",
    "http://evil.example/", "x y", "a%zz",
]


@pytest.mark.parametrize("tail", BAD_TAILS)
def test_upstream_target_refuses(tail):
    assert pizza.upstream_target(UI + tail, "") is None


@pytest.mark.parametrize(("tail", "query", "want"), [
    ("", "", "/"), ("threads", "", "/threads"),
    ("threads/t%201", "a=1&b=%20", "/threads/t%201?a=1&b=%20"),
    ("assets/index-abc.js", "", "/assets/index-abc.js"), ("threads/", "", "/threads/"),
])
def test_upstream_target_accepts(tail, query, want):
    assert pizza.upstream_target(UI + tail, query) == want


def test_query_cannot_choose_the_upstream(client, sidecar):
    r = client.get(UI + "threads?url=http://evil.example/&host=evil.example")
    assert r.status_code == 200
    got = _api_calls(sidecar)[-1]
    assert got["path"] == "/threads?url=http://evil.example/&host=evil.example"
    assert got["headers"]["host"].startswith("127.0.0.1:")


def test_encoded_traversal_on_the_wire_never_reaches_upstream(client, sidecar):
    before = len(_api_calls(sidecar))
    for tail in ("%2e%2e/ping", "a%2fb", "%252e%252e/ping", "a%5cb"):
        assert client.get(UI + tail).status_code == 400, tail
    assert len(_api_calls(sidecar)) == before
    assert client.get(UI + "ping").status_code == 200        # control


def test_upstream_url_must_stay_loopback_without_path(monkeypatch):
    for bad in ("http://example.com", "https://127.0.0.1:7782", "http://127.0.0.1:7782/x",
                "http://user:pw@127.0.0.1:7782"):
        monkeypatch.setenv("DASHBOARD_PIZZA_URL", bad)
        with pytest.raises(ValueError):
            pizza.pizza_url()
    monkeypatch.setenv("DASHBOARD_PIZZA_URL", "http://localhost:7782/")
    assert pizza.pizza_url() == "http://localhost:7782"


def test_redirect_is_not_followed_nor_relayed(client, sidecar):
    r = client.get(UI + "redirect", follow_redirects=False)
    assert r.status_code == 502
    assert "location" not in r.headers
    assert [rec["path"] for rec in _api_calls(sidecar)][-1] == "/redirect"   # exactly one hop


def test_mount_without_slash_redirects_relatively(client):
    r = client.get("/api/pizza/ui", follow_redirects=False)
    assert r.status_code == 307 and r.headers["location"] == "ui/"


# ── active content ───────────────────────────────────────────────────────────
def test_active_attachment_is_neutralized(client):
    r = client.get(UI + "attachments/evil")
    assert r.headers["content-type"] == "application/octet-stream"
    assert r.headers["content-disposition"] == "attachment"
    assert r.headers["content-security-policy"].startswith("sandbox")
    # control: a passive type keeps its type
    ok = client.get(UI + "attachments/pic")
    assert ok.headers["content-type"] == "image/png"
    assert "content-disposition" not in ok.headers


# ── SSE ──────────────────────────────────────────────────────────────────────
def test_event_stream_is_relayed(client, sidecar):
    with client.stream("GET", UI + "threads/events", headers={"Accept": "text/event-stream"}) as r:
        assert r.status_code == 200
        assert r.headers["content-type"].startswith("text/event-stream")
        assert r.headers["cache-control"] == "no-cache"
        text = "".join(r.iter_text())
    assert "event: ready" in text and "event: heartbeat" in text
    assert _api_calls(sidecar)[-1]["headers"]["authorization"] == f"Bearer {TOKEN}"


# ── unavailable ──────────────────────────────────────────────────────────────
def test_unavailable_sidecar_is_a_502_without_the_address(ecosystem, monkeypatch):
    monkeypatch.setenv("DASHBOARD_PIZZA_URL", "http://127.0.0.1:9")
    pizza._reset_token_cache()
    r = direct_client(_app(ecosystem)).get(UI + "threads")
    assert r.status_code == 502
    assert "127.0.0.1" not in r.text


# ── behind the gateway (signed) ──────────────────────────────────────────────
@pytest.fixture()
def proxied(ecosystem, sidecar, monkeypatch) -> TestClient:
    monkeypatch.setenv("KIROCREW_PROXY_SECRET", SECRET)
    return TestClient(_app(ecosystem), base_url=PROXY_BASE)


def test_proxied_config_points_at_the_gateway_mount(proxied):
    target = UI + "pizza-config.js"
    r = proxied.get(target, headers=_signed("GET", target))
    assert r.status_code == 200
    assert '"apiBase": "/apps/agent-dashboard/api/pizza/ui"' in r.text
    assert TOKEN not in r.text
    # control: unsigned is refused in managed mode
    assert proxied.get(target).status_code == 403


def test_proxied_write_needs_owner_session(proxied, sidecar):
    target, body = UI + "threads", b'{"title":"x"}'
    before = len(_api_calls(sidecar))
    r = proxied.post(target, content=body, headers=_signed("POST", target, body, kind="app-token"))
    assert r.status_code == 403 and len(_api_calls(sidecar)) == before
    r = proxied.post(target, content=body,
                     headers={**_signed("POST", target, body, kind="owner-session"),
                              "Content-Type": "application/json", "Cookie": "mc_token=x"})
    assert r.status_code == 200
    h = _api_calls(sidecar)[-1]["headers"]
    assert h["authorization"] == f"Bearer {TOKEN}"
    assert not [k for k in h if k.startswith("x-kirocrew")] and "cookie" not in h


@pytest.mark.skipif(not KIROCREW_PROXY_AUTH, reason="KiroCrew 0.13.1.2 not installed")
def test_installed_gateway_signer_reaches_pizza(proxied, sidecar):
    target = UI + "threads?limit=1"
    assert proxied.get(target, headers=_gateway_headers("GET", target)).status_code == 200
    body = b'{"pinned":true}'
    target = UI + "threads/t-1"
    owner = _gateway_headers("PATCH", target, body, kind="owner-session", owner="owner-test")
    r = proxied.patch(target, content=body, headers=owner)
    assert r.status_code == 200
    assert _api_calls(sidecar)[-1]["method"] == "PATCH"
