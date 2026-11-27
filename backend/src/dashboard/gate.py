"""Request gate: the one place that decides whether an HTTP request may reach a route.

Every HTTP request except the host's health probe must be one of exactly two kinds:

- **direct**: ``Host`` is one of ours (``guard.allowed_hosts``) and, for every
  method that is not GET/HEAD/OPTIONS, ``Origin`` is ``http://<that same host>``.
- **proxied**: a valid KiroCrew v2 signature over method, raw request-target and
  body, with a nonce not seen before. A proxied request that writes must also
  carry a verified principal claim of kind ``owner-session``.

A request carrying ANY proxy header is judged as proxied and only as proxied, so
a broken signature never falls back to the direct rules. Presence of a header
proves nothing; only the HMAC does. Everything refused gets the same terse body.

Pure ASGI, not ``@app.middleware("http")``: the body has to be read once for the
HMAC and then handed to the route unchanged, which ``BaseHTTPMiddleware`` does
not do reliably. WebSocket handshakes keep their own same-origin check
(``guard.websocket_allowed``); this gate covers ``http`` scopes.
"""

from __future__ import annotations

import json
from collections.abc import Callable

from . import proxy_auth
from .config import Settings
from .guard import allowed_hosts

HEALTH_PATH = "/healthz"
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
MAX_PROXIED_BODY = 8 * 1024 * 1024


def _headers(scope) -> dict[str, str]:
    # A repeated header is ambiguous for a security decision: keep it detectable.
    out: dict[str, str] = {}
    for k, v in scope.get("headers") or ():
        name = k.decode("latin-1").lower()
        value = v.decode("latin-1")
        out[name] = "\x00dup" if name in out else value
    return out


def raw_target(scope) -> str | None:
    """The request-target as it went on the wire: raw path plus raw query."""
    raw = scope.get("raw_path")
    if not raw:
        return None
    target = raw.decode("latin-1").split("?", 1)[0]
    qs = (scope.get("query_string") or b"").decode("latin-1")
    return f"{target}?{qs}" if qs else target


class RequestGate:
    def __init__(self, app, settings: Callable[[], Settings]) -> None:
        self.app = app
        self.settings = settings
        self.nonces = proxy_auth.ReplayCache()
        self.principals = proxy_auth.ReplayCache()

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http" or scope.get("path") == HEALTH_PATH:
            await self.app(scope, receive, send)
            return
        headers = _headers(scope)
        method = scope.get("method", "")
        if proxy_auth.PROXY_HEADERS & headers.keys():
            await self._proxied(scope, receive, send, headers, method)
            return
        # Under KiroCrew, direct loopback traffic would bypass the gateway's
        # session and per-app authorization. Host and Origin are only browser
        # controls; another local process can forge both. Managed mode therefore
        # accepts only the gateway's cryptographic proxy envelope. Standalone
        # mode keeps the direct same-origin contract.
        if proxy_auth.proxy_secret() or not self._direct_ok(headers, method):
            await _refuse(send, 403)
            return
        await self.app(scope, receive, send)

    def _direct_ok(self, headers: dict[str, str], method: str) -> bool:
        hosts = allowed_hosts(self.settings())
        host = headers.get("host", "").lower()
        if host not in hosts:
            return False
        if method in SAFE_METHODS:
            return True
        return headers.get("origin", "").lower() == f"http://{host}"

    async def _proxied(self, scope, receive, send, headers, method) -> None:
        body = await _read_body(receive, headers)
        target = raw_target(scope)
        if body is None or target is None:
            await _refuse(send, 401 if target is None else 413)
            return
        ok = proxy_auth.verify_request_v2(
            headers.get(proxy_auth.PROXY_V2_HEADER), headers.get(proxy_auth.PROXY_NONCE_HEADER),
            method=method, target=target, body=body, replay_cache=self.nonces)
        if not ok:
            await _refuse(send, 401)
            return
        if method not in SAFE_METHODS:
            claim = proxy_auth.verify_principal(
                headers.get(proxy_auth.PRINCIPAL_HEADER), method=method, target=target,
                body=body, replay_cache=self.principals)
            if claim is None or claim.kind != proxy_auth.PRINCIPAL_OWNER_SESSION:
                await _refuse(send, 403)
                return

        sent = False

        async def replay():
            nonlocal sent
            if sent:
                return await receive()
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}

        await self.app(scope, replay, send)


async def _read_body(receive, headers: dict[str, str]) -> bytes | None:
    """The whole request body, or ``None`` when it is over the cap."""
    declared = headers.get("content-length", "")
    if declared.isdigit() and int(declared) > MAX_PROXIED_BODY:
        return None
    chunks, size = [], 0
    while True:
        message = await receive()
        if message["type"] != "http.request":
            return b"".join(chunks)
        chunk = message.get("body", b"")
        size += len(chunk)
        if size > MAX_PROXIED_BODY:
            return None
        chunks.append(chunk)
        if not message.get("more_body", False):
            return b"".join(chunks)


async def _refuse(send, status: int) -> None:
    body = json.dumps({"detail": "request refused"}).encode()
    await send({"type": "http.response.start", "status": status,
                "headers": [(b"content-type", b"application/json"),
                            (b"content-length", str(len(body)).encode())]})
    await send({"type": "http.response.body", "body": body})
