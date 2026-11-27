"""RequestGate against the REAL app: every refusal is paired with an acceptance.

Signatures here come from two sources that share no code with the verifier in
``dashboard.proxy_auth``:

- ``_v2`` / ``_principal`` below, written from the wire format the gateway
  documents, not from the verifier's helpers;
- the INSTALLED KiroCrew gateway signer (``kiro_crew/apps/proxy_auth.py``), run
  in a subprocess by file path, so the vendored verifier is pinned against the
  real producer. Skipped when KiroCrew is not installed on this machine.

A refusal is only evidence when the same request, correctly formed, is accepted
by the same app instance - otherwise a 401 could be a broken route.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from fastapi import Request
from fastapi.testclient import TestClient

from dashboard.config import Settings, get_settings
from dashboard.datastore import Datastore
from dashboard.main import create_app

from .conftest import BASE_URL, direct_client

SECRET = "gate-test-secret-" + "s" * 24
# The gateway strips Host and talks to the backend URL, so a proxied request
# arrives under a host that is NOT on the direct allowlist.
PROXY_BASE = "http://127.0.0.1:54321"
MAX_BODY = 8 * 1024 * 1024
ECHO = "/api/_gate_test_echo"

_signer_source = os.environ.get("KIROCREW_PROXY_AUTH_SOURCE", "").strip()
KIROCREW_PROXY_AUTH = [Path(_signer_source)] if _signer_source else []


# ── independent signers (wire format, not the verifier's code) ───────────────
def _sha(body: bytes) -> str:
    return hashlib.sha256(body).hexdigest()


def _mac(message: str, secret: str = SECRET) -> str:
    return hmac.new(secret.encode(), message.encode(), hashlib.sha256).hexdigest()


def _v2(method: str, target: str, body: bytes = b"", *, ts: int | None = None,
        nonce: str | None = None, secret: str = SECRET) -> dict[str, str]:
    ts = int(time.time()) if ts is None else ts
    nonce = secrets.token_hex(16) if nonce is None else nonce
    sig = _mac(f"v2:{ts}:{nonce}:{method}:{target}:{_sha(body)}", secret)
    return {"X-KiroCrew-Proxy-Nonce": nonce, "X-KiroCrew-Proxy-V2": f"{ts}:{sig}"}


def _principal(kind: str, method: str, target: str, body: bytes = b"", *,
               owner: str | None = None, issued: int | None = None,
               request_id: str | None = None, secret: str = SECRET) -> str:
    if owner is None:
        owner = "owner-test" if kind == "owner-session" else ""
    claim = {"version": 1, "kind": kind, "ownerId": owner,
             "issuedAt": int(time.time()) if issued is None else issued,
             "requestId": request_id or secrets.token_hex(16)}
    raw = json.dumps(claim, sort_keys=True, separators=(",", ":")).encode()
    encoded = base64.urlsafe_b64encode(raw).decode().rstrip("=")
    message = "\n".join(("kirocrew-proxy-principal-v1", str(claim["issuedAt"]), method,
                         target, _sha(body), encoded))
    return f"{encoded}.{_mac(message, secret)}"


def _signed(method: str, target: str, body: bytes = b"", *, kind: str | None = None,
            **principal_kw) -> dict[str, str]:
    headers = _v2(method, target, body)
    if kind is not None:
        headers["X-KiroCrew-Principal"] = _principal(kind, method, target, body,
                                                     **principal_kw)
    return headers


# ── fixtures ─────────────────────────────────────────────────────────────────
def _app(settings: Settings):
    app = create_app()
    app.dependency_overrides[get_settings] = lambda: settings

    # Test-only route on the REAL app (inside the gate): reports the exact bytes
    # the endpoint received, so "body reaches the route unchanged" is measured.
    @app.post(ECHO)
    async def _echo(request: Request):
        body = await request.body()
        return {"len": len(body), "sha256": _sha(body)}

    return app


@pytest.fixture()
def secret_env(monkeypatch):
    monkeypatch.setenv("KIROCREW_PROXY_SECRET", SECRET)


@pytest.fixture()
def app(ecosystem: Settings):
    return _app(ecosystem)


@pytest.fixture()
def direct(app) -> TestClient:
    return direct_client(app)


@pytest.fixture()
def proxied(ecosystem: Settings, secret_env) -> TestClient:
    return TestClient(_app(ecosystem), base_url=PROXY_BASE)


@pytest.fixture()
def ack_file(ecosystem: Settings) -> Path:
    path = Datastore(ecosystem)._ack_path
    assert not path.exists()
    return path


ACK = "/api/alerts/ack"


def _ack_body(*ids: str) -> bytes:
    return json.dumps({"ids": list(ids)}).encode()


JSON = {"content-type": "application/json"}


# ── health ───────────────────────────────────────────────────────────────────
def test_health_stays_unauthenticated(proxied):
    """The gateway probes /healthz unsigned and on its own Host."""
    junk = {"X-KiroCrew-Proxy-V2": "garbage", "Host": "evil.example"}
    assert proxied.get("/healthz", headers=junk).status_code == 200
    assert proxied.get("/healthz").status_code == 200
    # control: the same unsigned, foreign-host request on any other route is refused
    assert proxied.get("/api/queue", headers=junk).status_code == 401
    assert proxied.get("/api/queue").status_code == 403


# ── direct ───────────────────────────────────────────────────────────────────
def test_direct_read_allowed_and_rebinding_refused(direct):
    assert direct.get("/api/queue").status_code == 200
    r = direct.get("/api/queue", headers={"Host": "attacker.example:7780"})
    assert r.status_code == 403
    assert r.json() == {"detail": "request refused"}
    # HEAD/OPTIONS are reads too, and also host-bound
    assert direct.head("/api/queue", headers={"Host": "attacker.example"}).status_code == 403


def test_direct_write_allowed_same_origin(direct, ack_file):
    r = direct.post(ACK, content=_ack_body("a1"), headers=JSON)
    assert r.status_code == 200
    assert json.loads(ack_file.read_text(encoding="utf-8")) == ["a1"]


@pytest.mark.parametrize("headers", [
    {"origin": "http://evil.example"},                                      # cross-site
    {"origin": "null"},                                                     # sandboxed frame
    {"origin": "http://127.0.0.1:7780"},                                    # other allowed host
    {"origin": "https://localhost:7780"},                                   # scheme mismatch
    {"origin": "http://evil.example", "content-type": "text/plain"},        # CSRF simple form
    {"origin": "http://evil.example",
     "content-type": "application/x-www-form-urlencoded"},
], ids=["cross-site", "null", "other-host", "https", "text-plain", "form"])
def test_direct_write_csrf_refused(direct, ack_file, headers):
    r = direct.post(ACK, content=_ack_body("csrf"), headers={**JSON, **headers})
    assert r.status_code == 403
    assert not ack_file.exists()


def test_direct_write_without_origin_refused(app, ack_file):
    bare = TestClient(app, base_url=BASE_URL)            # no default Origin
    assert bare.post(ACK, content=_ack_body("x"), headers=JSON).status_code == 403
    assert not ack_file.exists()
    # control: same client, Origin added, writes
    r = bare.post(ACK, content=_ack_body("x"), headers={**JSON, "origin": BASE_URL})
    assert r.status_code == 200


def test_direct_write_rebinding_host_refused_even_with_matching_origin(direct, ack_file):
    evil = "attacker.example:7780"
    r = direct.post(ACK, content=_ack_body("x"),
                    headers={**JSON, "Host": evil, "origin": f"http://{evil}"})
    assert r.status_code == 403
    assert not ack_file.exists()


# ── any proxy header means proxied-only, never a direct fallback ─────────────
@pytest.mark.parametrize("header", [
    {"X-KiroCrew-Proxy": "1:deadbeef"},
    {"X-KiroCrew-Proxy-V2": "garbage"},
    {"X-KiroCrew-Proxy-V2": ""},
    {"X-KiroCrew-Proxy-Nonce": "0" * 32},
    {"X-KiroCrew-Principal": "x.y"},
    {"x-kirocrew-proxy-v2": f"{int(time.time())}:" + "0" * 64,
     "x-kirocrew-proxy-nonce": "0" * 32},
], ids=["v1-only", "v2-garbage", "v2-empty", "nonce-only", "principal-only", "v2-zero-mac"])
def test_malformed_proxy_header_never_falls_back_to_direct(direct, ack_file, header):
    # control first: without the header this exact request is accepted
    assert direct.get("/api/queue").status_code == 200
    assert direct.get("/api/queue", headers=header).status_code == 401
    r = direct.post(ACK, content=_ack_body("fallback"), headers={**JSON, **header})
    assert r.status_code == 401
    assert not ack_file.exists()


# ── proxied v2 ───────────────────────────────────────────────────────────────
def test_valid_v2_get_accepted_and_replay_refused(proxied):
    headers = _signed("GET", "/api/queue")
    assert proxied.get("/api/queue", headers=headers).status_code == 200
    assert proxied.get("/api/queue", headers=headers).status_code == 401


def test_v2_signs_raw_target_with_query(proxied):
    raw = "/api/queue?x=a%20b%2Bc"
    assert proxied.get(raw, headers=_signed("GET", raw)).status_code == 200
    # control: the DECODED form is a different target and must not verify
    assert proxied.get(raw, headers=_signed("GET", "/api/queue?x=a b+c")).status_code == 401
    assert proxied.get(raw, headers=_signed("GET", "/api/queue")).status_code == 401


def test_v2_refusals(proxied):
    now = int(time.time())
    target = "/api/queue"
    cases = {
        "stale": _v2("GET", target, ts=now - 61),
        "future": _v2("GET", target, ts=now + 61),
        "wrong-secret": _v2("GET", target, secret="other"),
        "bad-target": _v2("GET", "/api/overview"),
        "bad-method": _v2("POST", target),
        "bad-body": _v2("GET", target, b"x"),
        "nonce-upper": _v2("GET", target, nonce="A" * 32),
        "nonce-short": _v2("GET", target, nonce="a" * 31),
        "nonce-long": _v2("GET", target, nonce="a" * 33),
        # non-ASCII digit: str.isdigit() alone would admit it
        "ts-nonascii-digit": {**_v2("GET", target),
                              "X-KiroCrew-Proxy-V2": "\u00b2:".encode("latin-1") + b"0" * 64},
        "ts-sign": {**_v2("GET", target), "X-KiroCrew-Proxy-V2": f"+{now}:" + "0" * 64},
    }
    for name, headers in cases.items():
        assert proxied.get(target, headers=headers).status_code == 401, name
    # control: just inside the window is accepted
    assert proxied.get(target, headers=_v2("GET", target, ts=now - 55)).status_code == 200


def test_nonce_replay_with_fresh_signature_refused(proxied):
    nonce = secrets.token_hex(16)
    first = _v2("GET", "/api/queue", nonce=nonce)
    assert proxied.get("/api/queue", headers=first).status_code == 200
    # a new, valid MAC (new ts) cannot reuse a consumed nonce
    again = _v2("GET", "/api/queue", nonce=nonce, ts=int(time.time()) - 1)
    assert proxied.get("/api/queue", headers=again).status_code == 401


def test_proxied_without_secret_fails_closed(proxied, monkeypatch):
    monkeypatch.delenv("KIROCREW_PROXY_SECRET")
    assert proxied.get("/api/queue", headers=_signed("GET", "/api/queue")).status_code == 401
    monkeypatch.setenv("KIROCREW_PROXY_SECRET", "")
    assert proxied.get("/api/queue", headers=_signed("GET", "/api/queue")).status_code == 401


def test_duplicate_security_headers_refused(direct, proxied):
    # a second Host, even if one copy is ours, is ambiguous: refuse
    r = direct.get("/api/queue", headers=[("host", "localhost:7780"), ("host", "evil.example")])
    assert r.status_code == 403
    h = _signed("GET", "/api/queue")
    dup = [(k, v) for k, v in h.items()] + [("X-KiroCrew-Proxy-V2", h["X-KiroCrew-Proxy-V2"])]
    assert proxied.get("/api/queue", headers=dup).status_code == 401
    assert proxied.get("/api/queue", headers=_signed("GET", "/api/queue")).status_code == 200


# ── proxied writes need a verified owner principal ───────────────────────────
def test_owner_principal_write_accepted(proxied, ack_file):
    body = _ack_body("owner-1", "çã-ü")
    r = proxied.post(ACK, content=body, headers={**JSON, **_signed("POST", ACK, body,
                                                                    kind="owner-session")})
    assert r.status_code == 200
    assert sorted(json.loads(ack_file.read_text(encoding="utf-8"))) == sorted(["owner-1", "çã-ü"])


@pytest.mark.parametrize("kind", ["app-token", "none", "agent-tool"])
def test_non_owner_principal_write_refused(proxied, ack_file, kind):
    body = _ack_body("x")
    r = proxied.post(ACK, content=body, headers={**JSON, **_signed("POST", ACK, body, kind=kind)})
    assert r.status_code == 403
    assert not ack_file.exists()


def test_missing_principal_write_refused(proxied, ack_file):
    body = _ack_body("x")
    assert proxied.post(ACK, content=body,
                        headers={**JSON, **_signed("POST", ACK, body)}).status_code == 403
    assert not ack_file.exists()


def test_malformed_principal_write_refused(proxied, ack_file):
    body = _ack_body("x")
    good = _principal("owner-session", "POST", ACK, body)
    encoded, sig = good.rsplit(".", 1)
    now = int(time.time())
    bad = {
        "no-dot": encoded + sig,
        "bad-b64": "!!!." + sig,
        "flipped-sig": f"{encoded}.{sig[:-1]}{'0' if sig[-1] != '0' else '1'}",
        "wrong-secret": _principal("owner-session", "POST", ACK, body, secret="other"),
        "other-body": _principal("owner-session", "POST", ACK, b"{}"),
        "other-target": _principal("owner-session", "POST", "/api/queue/enqueue", body),
        "other-method": _principal("owner-session", "PUT", ACK, body),
        "stale": _principal("owner-session", "POST", ACK, body, issued=now - 61),
        "owner-empty": _principal("owner-session", "POST", ACK, body, owner=""),
        "app-token-with-owner": _principal("app-token", "POST", ACK, body, owner="owner-test"),
        "oversize": "a" * 5000 + "." + sig,
    }
    for name, value in bad.items():
        headers = {**JSON, **_v2("POST", ACK, body), "X-KiroCrew-Principal": value}
        assert proxied.post(ACK, content=body, headers=headers).status_code == 403, name
    assert not ack_file.exists()
    # control: the untouched claim, fresh nonce, is accepted
    headers = {**JSON, **_v2("POST", ACK, body), "X-KiroCrew-Principal": good}
    assert proxied.post(ACK, content=body, headers=headers).status_code == 200


def test_replayed_principal_refused_even_with_fresh_v2(proxied, ack_file):
    body = _ack_body("x")
    claim = _principal("owner-session", "POST", ACK, body)
    first = {**JSON, **_v2("POST", ACK, body), "X-KiroCrew-Principal": claim}
    assert proxied.post(ACK, content=body, headers=first).status_code == 200
    ack_file.unlink()
    second = {**JSON, **_v2("POST", ACK, body), "X-KiroCrew-Principal": claim}
    assert proxied.post(ACK, content=body, headers=second).status_code == 403
    assert not ack_file.exists()


# ── body integrity and size cap ──────────────────────────────────────────────
def _post_echo(client, body: bytes, *, content=None):
    headers = {"content-type": "application/octet-stream",
               **_signed("POST", ECHO, body, kind="owner-session")}
    return client.post(ECHO, content=body if content is None else content, headers=headers)


def test_body_reaches_endpoint_unchanged(proxied):
    body = bytes(range(256)) * 4096 + "fim çã".encode()        # ~1 MiB, binary + UTF-8
    r = _post_echo(proxied, body)
    assert r.status_code == 200
    assert r.json() == {"len": len(body), "sha256": _sha(body)}


def test_body_reaches_endpoint_unchanged_when_streamed(proxied):
    body = os.urandom(300_000)
    chunks = (body[i:i + 65536] for i in range(0, len(body), 65536))
    r = _post_echo(proxied, body, content=chunks)
    assert r.status_code == 200
    assert r.json() == {"len": len(body), "sha256": _sha(body)}


def test_body_cap_exact_limit_passes_and_one_over_refused(proxied):
    at_cap = b"a" * MAX_BODY
    r = _post_echo(proxied, at_cap)
    assert r.status_code == 200
    assert r.json()["len"] == MAX_BODY
    over = b"a" * (MAX_BODY + 1)
    assert _post_echo(proxied, over).status_code == 413


def _chunks(data: bytes, size: int = 1 << 20):
    return (data[i:i + size] for i in range(0, len(data), size))


def test_body_cap_without_content_length(proxied):
    """Chunked upload: only the streaming counter can refuse it."""
    at_cap = b"b" * MAX_BODY
    r = _post_echo(proxied, at_cap, content=_chunks(at_cap))
    assert r.status_code == 200
    assert r.json()["len"] == MAX_BODY
    over = b"b" * (MAX_BODY + 1)
    assert _post_echo(proxied, over, content=_chunks(over)).status_code == 413


def test_declared_oversize_refused_before_reading_body(app, secret_env):
    """Content-Length over the cap is refused without buffering a single byte."""
    import anyio

    target = "/api/queue/enqueue"
    sent: list[dict] = []
    calls = 0

    async def receive():
        nonlocal calls
        calls += 1
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)

    def scope(length: int) -> dict:
        headers = {**_signed("POST", target, kind="owner-session"),
                   "content-length": str(length), "host": "127.0.0.1:54321"}
        return {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
                "method": "POST", "scheme": "http", "path": target,
                "raw_path": target.encode(), "query_string": b"", "root_path": "",
                "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
                "client": ("127.0.0.1", 1), "server": ("127.0.0.1", 54321)}

    anyio.run(app, scope(MAX_BODY + 1), receive, send)
    assert sent[0]["status"] == 413
    assert calls == 0
    # control: at the cap the gate reads the body; the MAC binds the bytes that
    # arrived (b""), not the declared length, so the request reaches the route
    # (422: enqueue with no JSON body), never 413
    sent.clear()
    anyio.run(app, scope(MAX_BODY), receive, send)
    assert calls == 1
    assert sent[0]["status"] == 422


# ── installed KiroCrew gateway signer (the real producer) ────────────────────
_GATEWAY_SIGNER = r"""
import importlib.util, json, sys, time
spec = importlib.util.spec_from_file_location("kc_proxy_auth", sys.argv[1])
m = importlib.util.module_from_spec(spec); sys.modules[spec.name] = m
spec.loader.exec_module(m)
req = json.loads(sys.stdin.read())
body = bytes.fromhex(req["body"])
nonce = m.new_proxy_nonce()
ts = int(time.time())
out = {m.PROXY_NONCE_HEADER: nonce,
       m.PROXY_V2_HEADER: m.sign_proxy_request_v2(secret=req["secret"], ts=ts, nonce=nonce,
                                                  method=req["method"], target=req["target"],
                                                  body=body)}
if req.get("kind"):
    out[m.PROXY_PRINCIPAL_HEADER] = m.sign_proxy_principal_claim(
        kind=req["kind"], owner_id=req["owner"], method=req["method"],
        target=req["target"], body=body, secret=req["secret"])
print(json.dumps(out))
"""


def _gateway_headers(method: str, target: str, body: bytes = b"", kind: str | None = None,
                     owner: str = "") -> dict[str, str]:
    req = {"secret": SECRET, "method": method, "target": target, "body": body.hex(),
           "kind": kind, "owner": owner}
    out = subprocess.run([sys.executable, "-c", _GATEWAY_SIGNER, str(KIROCREW_PROXY_AUTH[0])],
                         input=json.dumps(req), capture_output=True, text=True, timeout=30,
                         env={"PATH": os.environ.get("PATH", "")}, check=True)
    return json.loads(out.stdout)


@pytest.mark.skipif(not KIROCREW_PROXY_AUTH, reason="KiroCrew 0.13.1.2 not installed")
def test_installed_gateway_signer_is_accepted(proxied, ack_file):
    target = "/api/queue?x=a%20b"
    assert proxied.get(target, headers=_gateway_headers("GET", target)).status_code == 200
    body = _ack_body("from-gateway")
    owner = _gateway_headers("POST", ACK, body, kind="owner-session", owner="owner-test")
    assert proxied.post(ACK, content=body, headers={**JSON, **owner}).status_code == 200
    assert json.loads(ack_file.read_text(encoding="utf-8")) == ["from-gateway"]
    ack_file.unlink()
    # control from the same producer: a non-owner claim cannot write
    app_token = _gateway_headers("POST", ACK, body, kind="app-token")
    assert proxied.post(ACK, content=body, headers={**JSON, **app_token}).status_code == 403
    assert not ack_file.exists()


# ── static files: encoded traversal and symlinks ─────────────────────────────
MARKER = "TOP-SECRET-OUTSIDE-DIST"


@pytest.fixture()
def dist(tmp_path, monkeypatch):
    import dashboard.main as main_mod

    outside = tmp_path / "secret.txt"
    outside.write_text(MARKER, encoding="utf-8")
    (tmp_path / "secretdir").mkdir()
    (tmp_path / "secretdir" / "s.txt").write_text(MARKER, encoding="utf-8")
    root = tmp_path / "web" / "dist"
    (root / "assets").mkdir(parents=True)
    (root / "index.html").write_text("<html>INDEX</html>", encoding="utf-8")
    (root / "favicon.svg").write_text("<svg>FAV</svg>", encoding="utf-8")
    (root / "assets" / "app-1.js").write_text("ASSET", encoding="utf-8")
    (root / "link.txt").symlink_to(outside)
    (root / "linkdir").symlink_to(tmp_path / "secretdir")
    (root / "assets" / "link.js").symlink_to(outside)
    monkeypatch.setattr(main_mod, "FRONTEND_DIST", root)
    return root


TRAVERSALS = [
    "/%2e%2e/secret.txt", "/%2e%2e%2fsecret.txt", "/..%2fsecret.txt", "/..%2F..%2Fsecret.txt",
    "/%252e%252e/secret.txt", "/..%5csecret.txt", "/%2e%2e%5csecret.txt",
    "/link.txt", "/linkdir/s.txt", "/linkdir%2fs.txt",
    "/assets/link.js", "/assets/..%2f..%2fsecret.txt", "/assets/%2e%2e/%2e%2e/secret.txt",
    "/%00/../secret.txt", "/assets/%2e%2e%2f%2e%2e%2fsecret.txt",
]


def test_encoded_traversal_and_symlinks_testclient(dist, ecosystem):
    c = direct_client(_app(ecosystem))
    assert "FAV" in c.get("/favicon.svg").text                      # control: real file served
    assert c.get("/assets/app-1.js").text == "ASSET"
    for path in TRAVERSALS:
        r = c.get(path)
        assert MARKER not in r.text, path


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _raw_get(port: int, target: str, headers: dict[str, str]) -> bytes:
    lines = [f"GET {target} HTTP/1.1", "Host: localhost:7780", "Connection: close",
             *(f"{k}: {v}" for k, v in headers.items()), "", ""]
    with socket.create_connection(("127.0.0.1", port), timeout=10) as s:
        s.sendall("\r\n".join(lines).encode("latin-1"))
        data = b""
        while chunk := s.recv(65536):
            data += chunk
    return data


@pytest.fixture()
def live(dist, ecosystem, secret_env):
    """The real app on real uvicorn: raw bytes on the wire, no client normalization."""
    import uvicorn

    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(_app(ecosystem), host="127.0.0.1", port=port,
                                           log_level="warning", lifespan="off"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 10
    while not server.started:
        assert time.time() < deadline, "uvicorn did not start"
        time.sleep(0.05)
    yield port
    server.should_exit = True
    thread.join(timeout=10)


def test_encoded_traversal_and_symlinks_on_the_wire(live):
    raw = [*TRAVERSALS, "/../secret.txt", "/assets/../../secret.txt", "/..\\secret.txt",
           "//secret.txt", "/./../secret.txt"]
    control = "/favicon.svg"
    assert b"FAV" in _raw_get(live, control, _signed("GET", control))
    for target in raw:
        response = _raw_get(live, target, _signed("GET", target))
        assert MARKER.encode() not in response, target


def test_v2_target_matches_uvicorn_raw_path(live):
    """TestClient and uvicorn build ``raw_path`` independently; the HMAC must hold on both."""
    target = "/api/queue?x=a%20b%2Bc&y=%C3%A7"
    ok = _raw_get(live, target, _signed("GET", target))
    assert ok.startswith(b"HTTP/1.1 200"), ok[:80]
    bad = _raw_get(live, target, _signed("GET", "/api/queue?x=a b+c&y=ç"))
    assert bad.startswith(b"HTTP/1.1 401"), bad[:80]
    # percent-encoded path: signature is over the encoded bytes, not the decoded path
    enc = "/api/%71ueue"
    assert _raw_get(live, enc, _signed("GET", enc)).startswith(b"HTTP/1.1 200")
    assert _raw_get(live, enc, _signed("GET", "/api/queue")).startswith(b"HTTP/1.1 401")


# ── managed mode: direct loopback is never an authentication path ───────────
# Host and Origin are browser controls, not credentials. Another local process
# can forge both, so a backend carrying KIROCREW_PROXY_SECRET accepts HTTP only
# through the signed gateway proxy and refuses direct WebSocket upgrades.
FORGED = {"Host": "localhost:7780", "Origin": "http://localhost:7780"}


def test_managed_mode_refuses_forged_direct_write(proxied, ack_file):
    r = proxied.post(ACK, content=_ack_body("local-process"), headers={**JSON, **FORGED})
    assert r.status_code in (401, 403)


def test_managed_mode_refuses_forged_direct_websocket(proxied):
    from starlette.websockets import WebSocketDisconnect

    try:
        with proxied.websocket_connect("/ws/events", headers={"Host": "localhost:7780"}):
            pass
    except WebSocketDisconnect:
        return
    pytest.fail("handshake accepted without any gateway signature")
