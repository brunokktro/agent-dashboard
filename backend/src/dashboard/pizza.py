"""Health adapter and fixed same-origin proxy for the loopback Pizza Bot sidecar.

The sidecar listens on loopback only (``DASHBOARD_PIZZA_URL``). A browser that
reaches the dashboard through the KiroCrew gateway cannot reach that port, so
the Pizza UI and its API are served under ``/api/pizza/ui/`` and relayed here.

The proxy is deliberately narrow:

- the upstream is the configured loopback URL and nothing else; the browser
  only chooses a path below it, and that path is validated (no traversal, no
  backslash, NUL, double encoding or encoded separators) and decoded exactly
  once - every policy decision is made on that decoded form, the one the
  sidecar routes on;
- redirects are never followed and never relayed;
- credentials the browser sends (cookies, Authorization, gateway headers) are
  dropped; the sidecar's own bearer, read from its loopback ``/pizza-config.js``,
  is added server-side and never reaches the browser, a log or an error;
- the browser gets a synthesized ``pizza-config.js`` without ``apiToken``, and
  an index rewritten to relative URLs with a nonce on its one inline script;
  any relayed body, stream chunk or header carrying the bearer fails closed;
- non-stream bodies are size-capped both ways; event streams are relayed with
  an idle bound; active content outside the app's own shell and bundle is
  served as a download (every XML flavour included); a stream's upstream
  socket closes when the browser leaves.

Writes through here are still writes: the outer RequestGate requires a direct
same-origin request standalone, or a signed owner-session request behind the
gateway, before this router runs.
"""

from __future__ import annotations

import asyncio
import contextlib
import http.client
import json
import logging
import os
import re
import secrets
import socket
import threading
import time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import unquote, urlparse
from urllib.request import Request as UrlRequest
from urllib.request import urlopen

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response, StreamingResponse
from starlette.concurrency import run_in_threadpool

from . import proxy_auth
from .config import APP_NAME_RE

router = APIRouter(prefix="/api/pizza", tags=["pizza"])
logger = logging.getLogger(__name__)
_DEFAULT_URL = "http://127.0.0.1:7782"

UI_PATH = "/api/pizza/ui/"
PROXY_METHODS = ["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"]
MAX_REQUEST_BODY = 12 * 1024 * 1024   # attachments are 10 MiB plus multipart framing
MAX_RESPONSE_BODY = 16 * 1024 * 1024  # largest bundle chunk today is ~1.2 MB
MAX_CONFIG_BYTES = 4096
CONNECT_TIMEOUT = 2.0
READ_TIMEOUT = 30.0
STREAM_IDLE_TIMEOUT = 60.0            # the sidecar heartbeats every 15 s
READER_JOIN_TIMEOUT = 5.0             # a shut-down reader wakes in milliseconds
TOKEN_TTL = 30.0


def _app_name() -> str:
    try:
        manifest = Path(__file__).resolve().parents[3] / "app.json"
        name = json.loads(manifest.read_text(encoding="utf-8")).get("name")
    except (OSError, ValueError):
        name = None
    valid = isinstance(name, str) and APP_NAME_RE.fullmatch(name)
    return name if valid else "agent-dashboard"


# The gateway forwards /apps/<name>/api/<path> to /api/<path>; the app name is
# the manifest's, so the browser-side mount is known here without trusting the
# request for it.
GATEWAY_MOUNT = f"/apps/{_app_name()}"


def pizza_url() -> str:
    """Return the configured loopback sidecar URL without a trailing slash."""
    value = os.environ.get("DASHBOARD_PIZZA_URL", _DEFAULT_URL).rstrip("/")
    parsed = urlparse(value)
    if parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "localhost", "::1"}:
        raise ValueError("DASHBOARD_PIZZA_URL must be a loopback HTTP URL")
    if parsed.path or parsed.query or parsed.fragment or parsed.username or parsed.password:
        raise ValueError("DASHBOARD_PIZZA_URL must be a loopback HTTP URL")
    return value


def _get_json(path: str) -> dict:
    req = UrlRequest(f"{pizza_url()}{path}", headers={"Accept": "application/json"})
    with urlopen(req, timeout=2) as response:  # noqa: S310 - URL is loopback-validated above
        return json.loads(response.read(65_536))


def build_status() -> dict:
    """Probe both liveness and protocol compatibility, never returning fake health."""
    try:
        ping = _get_json("/ping")
        root = _get_json("/")
        healthy = ping.get("status") == "Healthy"
        compatible = root.get("service") == "pizza-bot" and root.get("protocolVersion") == 1
        return {
            "available": healthy and compatible,
            "healthy": healthy,
            "compatible": compatible,
            "detail": (
                None
                if healthy and compatible
                else "Pizza Bot is not ready or protocol v1 is unavailable"
            ),
            "service": root.get("service"),
            "protocol_version": root.get("protocolVersion"),
            "api_version": root.get("apiVersion"),
            "ui_path": UI_PATH,
        }
    except (OSError, ValueError, json.JSONDecodeError, HTTPError, URLError) as exc:
        return {
            "available": False,
            "healthy": False,
            "compatible": False,
            "detail": _scrub(str(exc)),
            "service": None,
            "protocol_version": None,
            "api_version": None,
            "ui_path": UI_PATH,
        }


def _scrub(text: str) -> str:
    """An error message without the loopback address the browser cannot use anyway."""
    try:
        return text.replace(pizza_url(), "the Pizza Bot sidecar")
    except ValueError:
        return text


@router.get("/status")
def get_status() -> dict:
    return build_status()


# ── sidecar bearer ───────────────────────────────────────────────────────────
_CONFIG_RE = re.compile(r"\s*window\.__PIZZA_CONFIG__\s*=\s*(\{[^\n]*\})\s*;?\s*")
_token_lock = threading.Lock()
_token_cache: tuple[float, str | None] = (0.0, None)


def parse_config_token(text: str) -> str | None:
    """``apiToken`` from the exact ``window.__PIZZA_CONFIG__ = {...};`` the sidecar emits."""
    match = _CONFIG_RE.fullmatch(text)
    if match is None:
        return None
    try:
        config = json.loads(match.group(1))
    except ValueError:
        return None
    token = config.get("apiToken") if isinstance(config, dict) else None
    if not isinstance(token, str) or not token or not token.isascii():
        return None
    if any(ord(c) < 0x21 or ord(c) == 0x7F for c in token):
        return None
    return token


def _fetch_token() -> str | None:
    host, port = _upstream()
    conn = http.client.HTTPConnection(host, port, timeout=CONNECT_TIMEOUT)
    try:
        conn.request("GET", "/pizza-config.js", headers={"Accept": "text/javascript"})
        resp = conn.getresponse()
        data = resp.read(MAX_CONFIG_BYTES + 1)
        if resp.status != 200 or len(data) > MAX_CONFIG_BYTES:
            return None
        return parse_config_token(data.decode("utf-8", "replace"))
    except (OSError, http.client.HTTPException, ValueError):
        return None
    finally:
        conn.close()


def sidecar_token() -> str | None:
    """The sidecar's bearer, cached briefly so a page load does not fetch it per request."""
    global _token_cache
    with _token_lock:
        expires, token = _token_cache
        now = time.monotonic()
        if now < expires:
            return token
        token = _fetch_token()
        _token_cache = (now + TOKEN_TTL, token)
        return token


def _reset_token_cache() -> None:
    global _token_cache
    with _token_lock:
        _token_cache = (0.0, None)


# ── path and header policy ───────────────────────────────────────────────────
def _upstream() -> tuple[str, int]:
    parsed = urlparse(pizza_url())
    return parsed.hostname or "127.0.0.1", parsed.port or 80


def canonical_tail(raw_path: str) -> str | None:
    """The tail below the mount, percent-decoded exactly once, or ``None`` when refused.

    ``raw_path`` is the path as it arrived on the wire. Its tail must be
    printable ASCII without a backslash, decode once to something with no ``%``
    left (no double encoding), no encoded separator, no NUL, and no
    ``.``/``..``/empty segment. This decoded form is what every policy decision
    (the reserved ``pizza-config.js``, active-content rules) is made on, because
    it is what the sidecar's router matches: deciding on the raw spelling let
    ``%70izza-config.js`` reach the sidecar's own config, bearer included.
    """
    if not raw_path.startswith(UI_PATH):
        return None
    rest = raw_path[len(UI_PATH):]
    if any(ord(c) < 0x21 or ord(c) > 0x7E for c in rest):
        return None
    if "\\" in rest or re.search(r"%(?:2f|5c|00)", rest, re.IGNORECASE):
        return None
    decoded = unquote(rest, errors="strict") if "%" in rest else rest
    if any(c in decoded for c in ("%", "\\", "\x00")):
        return None
    segments = decoded.split("/")
    if any(seg in (".", "..") for seg in segments) or "" in segments[:-1]:
        return None
    return decoded


def upstream_target(raw_path: str, query: str) -> str | None:
    """The request-target to send upstream, or ``None`` when the path is not acceptable.

    The path must pass :func:`canonical_tail`; the query must be printable ASCII.
    The tail keeps its original encoding upstream.
    """
    if canonical_tail(raw_path) is None:
        return None
    if any(ord(c) < 0x21 or ord(c) > 0x7E for c in query):
        return None
    rest = raw_path[len(UI_PATH):]
    return "/" + rest + (f"?{query}" if query else "")


# The one path the sidecar serves its bearer on. Matched on the DECODED tail.
CONFIG_PATH = "pizza-config.js"


# Request headers that must never reach the sidecar. Hop-by-hop by definition,
# caller credentials (the sidecar's bearer is added server-side), the gateway's
# own envelope, and forwarding hints the sidecar has no reason to trust.
_HOP_BY_HOP = frozenset({
    "connection", "keep-alive", "proxy-connection", "te", "trailer", "trailers",
    "transfer-encoding", "upgrade",
})
_DROP_REQUEST = _HOP_BY_HOP | frozenset({
    "host", "content-length", "accept-encoding", "cookie", "authorization",
    "proxy-authorization", "origin", "referer", "forwarded", "x-real-ip",
})
_DROP_REQUEST_PREFIXES = ("x-kirocrew-", "x-kiro-relay-", "x-forwarded-")


def forward_headers(items: list[tuple[str, str]]) -> dict[str, str]:
    named = {token.strip().lower() for key, value in items if key.lower() == "connection"
             for token in value.split(",")}
    out: dict[str, str] = {}
    for key, value in items:
        name = key.lower()
        if name in _DROP_REQUEST or name in named or name.startswith(_DROP_REQUEST_PREFIXES):
            continue
        out[name] = value
    out["accept-encoding"] = "identity"  # the index is rewritten; no compressed bodies
    return out


# Response headers worth relaying. Everything else (Set-Cookie, CORS, Location,
# the sidecar's own CSP, framing headers) is dropped; ours are set below.
_KEEP_RESPONSE = frozenset({
    "content-type", "cache-control", "etag", "last-modified", "expires",
    "content-disposition", "content-range", "accept-ranges", "x-accel-buffering",
})
_JS_TYPES = frozenset({"text/javascript", "application/javascript", "application/ecmascript",
                       "text/ecmascript", "module"})
_HTML_TYPES = frozenset({"text/html", "application/xhtml+xml"})
_XML_TYPES = frozenset({"text/xml", "application/xml", "image/svg+xml"})


def _media_type(content_type: str) -> str:
    return content_type.split(";", 1)[0].strip().lower()


def _is_index(rest: str) -> bool:
    return rest in ("", "index.html")


def _is_xml(media: str) -> bool:
    return media in _XML_TYPES or media.endswith("+xml")


def _active_allowed(rest: str, media: str) -> bool:
    """Whether a response that a browser would execute or render as a document may stay so.

    ``rest`` is the DECODED tail. XML of any flavour (``text/xml``, ``*+xml``,
    XSLT, RSS, XHTML) renders as a document and can run script, so it is a
    download, with one exception: the app's own SVG icons.
    """
    if media in _HTML_TYPES:
        return _is_index(rest) and media == "text/html"
    if media in _JS_TYPES:
        return rest.startswith("assets/") and rest.endswith((".js", ".mjs"))
    if _is_xml(media):
        return media == "image/svg+xml" and (rest.startswith("assets/")
                                             or ("/" not in rest and rest.endswith(".svg")))
    return True


def pizza_csp(nonce: str | None = None) -> str:
    script = f"'self' 'nonce-{nonce}'" if nonce else "'self'"
    return (
        f"default-src 'self'; script-src {script}; style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data: blob:; font-src 'self' data:; media-src 'self' blob:; "
        "connect-src 'self'; worker-src 'self' blob:; object-src 'none'; base-uri 'none'; "
        "form-action 'self'; frame-ancestors 'self'"
    )


def _security(nonce: str | None = None) -> dict[str, str]:
    return {"Content-Security-Policy": pizza_csp(nonce), "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "same-origin"}


_ROOT_REF = re.compile(r'(\s(?:src|href))="/(?!/)')
_INLINE_SCRIPT = re.compile(r"<script(?![^>]*\ssrc=)(?=[\s>])", re.IGNORECASE)


def rewrite_index(html: str, nonce: str) -> str:
    """Root-absolute references made relative to the mount; inline scripts carry the nonce."""
    html = _ROOT_REF.sub(r'\1="./', html)
    return _INLINE_SCRIPT.sub(f'<script nonce="{nonce}"', html)


def browser_config(request: Request) -> str:
    """``pizza-config.js`` for the browser: the proxied API base, never a token.

    The Pizza web app resolves ``apiBase`` with ``new URL(apiBase, location.origin)``,
    so a relative ``./`` would point at the origin root. It gets the absolute mount.
    """
    proxied = any(k.lower() in proxy_auth.PROXY_HEADERS for k in request.headers)
    base = (GATEWAY_MOUNT if proxied else "") + UI_PATH.rstrip("/")
    return f"window.__PIZZA_CONFIG__ = {json.dumps({'apiBase': base})};\n"


# ── the relay ────────────────────────────────────────────────────────────────
def _error(status: int, detail: str) -> JSONResponse:
    return JSONResponse({"detail": detail}, status_code=status, headers=_security())


class _Upstream:
    """One upstream exchange: the connection, its response and the socket under both.

    The socket is captured right after connect: for a ``Connection: close`` or
    non-chunked response ``getresponse`` hands the socket to the response and
    sets ``conn.sock`` to ``None``, so reading it back later is a ``None``.
    """

    __slots__ = ("conn", "resp", "sock")

    def __init__(self, conn: http.client.HTTPConnection, resp: http.client.HTTPResponse,
                 sock: socket.socket | None) -> None:
        self.conn, self.resp, self.sock = conn, resp, sock

    def shutdown(self) -> None:
        """End the exchange on the wire without blocking: the sidecar sees the
        close, and a reader thread blocked in ``recv`` wakes up. Safe from the
        event loop, because it never touches the buffered response file, whose
        lock a blocked reader holds."""
        if self.sock is not None:
            with contextlib.suppress(OSError):
                self.sock.shutdown(socket.SHUT_RDWR)

    def close(self) -> None:
        """Close for real, even while a reader thread is blocked on the socket.

        ``close`` alone does not wake a thread blocked in ``recv`` everywhere;
        ``shutdown`` does, so a relay never outlives the browser.
        """
        self.shutdown()
        with contextlib.suppress(OSError, AttributeError):
            self.resp.close()
        with contextlib.suppress(OSError):
            self.conn.close()
        if self.sock is not None:
            with contextlib.suppress(OSError):
                self.sock.close()


def _open(method: str, target: str, body: bytes | None, headers: dict[str, str]) -> _Upstream:
    host, port = _upstream()
    conn = http.client.HTTPConnection(host, port, timeout=CONNECT_TIMEOUT)
    sock = None
    try:
        conn.connect()
        sock = conn.sock
        sock.settimeout(READ_TIMEOUT)
        conn.request(method, target, body=body, headers=headers)
        return _Upstream(conn, conn.getresponse(), sock)
    except BaseException:
        if sock is not None:
            with contextlib.suppress(OSError):
                sock.close()
        conn.close()
        raise


def _read_capped(resp: http.client.HTTPResponse) -> bytes | None:
    data = resp.read(MAX_RESPONSE_BODY + 1)
    return None if len(data) > MAX_RESPONSE_BODY else data


def _token_forms(token: str | None) -> tuple[bytes, ...]:
    """Every spelling of the sidecar bearer that must never leave this process."""
    if not token:
        return ()
    raw = token.encode("utf-8")
    escaped = json.dumps(token)[1:-1].encode("utf-8")
    return tuple({raw, escaped})


def _leaks(data: bytes, forms: tuple[bytes, ...]) -> bool:
    return any(form in data for form in forms)


def _headers_leak(headers: dict[str, str], forms: tuple[bytes, ...]) -> bool:
    blob = "\n".join(f"{k}:{v}" for k, v in headers.items()).encode("utf-8", "replace")
    return _leaks(blob, forms)


def _read_chunk(resp: http.client.HTTPResponse) -> bytes:
    """One chunk of a streamed body; ``b""`` at the end or after any failure.

    ``read1`` handles chunked, Content-Length and connection-close bodies; a
    response whose file object is already gone (closed connection) reads as
    the end instead of dereferencing ``None``.
    """
    if resp.fp is None or resp.isclosed():
        return b""
    try:
        return resp.read1(65_536)
    except (OSError, ValueError, AttributeError, http.client.HTTPException):
        return b""


def _reader(up: _Upstream, loop: asyncio.AbstractEventLoop, queue: asyncio.Queue) -> None:
    """Pump the upstream stream into ``queue`` until it ends; ``b""`` marks the end.

    A dedicated daemon thread per stream, never the shared worker pool: an event
    stream blocks its reader for its whole life, and 40 open tabs would otherwise
    starve every synchronous endpoint of the dashboard.
    """
    try:
        while chunk := _read_chunk(up.resp):
            loop.call_soon_threadsafe(queue.put_nowait, chunk)
    finally:
        with contextlib.suppress(RuntimeError):   # the loop may already be closed
            loop.call_soon_threadsafe(queue.put_nowait, b"")


def _held_suffix(buf: bytes, forms: tuple[bytes, ...]) -> int:
    """Length of the longest suffix of ``buf`` that is a proper prefix of a bearer form.

    Those bytes may be the start of a bearer the next chunk completes, so they
    are held back instead of sent. Ordinary event text (``...\\n\\n``) matches no
    prefix and is never delayed.
    """
    held = 0
    for form in forms:
        for n in range(min(len(form) - 1, len(buf)), held, -1):
            if buf.endswith(form[:n]):
                held = n
                break
    return held


class _EventStream:
    """One relayed event stream: its upstream and its reader thread, released once.

    The response owns this, not the body generator. Starlette sends the status
    line BEFORE it first iterates the body, so a browser that leaves in between
    cancels a generator that never started, and its ``finally`` never runs: the
    upstream stayed open until the idle timeout (1 of 45 on the Windows runner).
    """

    def __init__(self, up: _Upstream) -> None:
        self.up = up
        self.reader: threading.Thread | None = None
        self._lock = threading.Lock()
        self._released = False

    def start_reader(self, loop: asyncio.AbstractEventLoop, queue: asyncio.Queue) -> None:
        with self._lock:
            if self._released:
                return
            self.reader = threading.Thread(target=_reader, args=(self.up, loop, queue),
                                           name="pizza-sse-reader", daemon=True)
            self.reader.start()

    def release(self) -> threading.Thread | None:
        """Release the upstream now, without ever blocking the caller.

        The socket is shut down here (non-blocking, wakes the reader); joining
        the reader and closing the buffered response happen on a short-lived
        closer thread, bounded by ``READER_JOIN_TIMEOUT``. Idempotent: returns
        the closer on the first call, ``None`` after.
        """
        with self._lock:
            if self._released:
                return None
            self._released = True
        self.up.shutdown()
        closer = threading.Thread(target=self._finish, name="pizza-sse-closer", daemon=True)
        closer.start()
        return closer

    def _finish(self) -> None:
        reader = self.reader
        if reader is not None:
            reader.join(READER_JOIN_TIMEOUT)
            if reader.is_alive():
                # Closing the response now would block on the buffer lock the
                # reader holds. The socket is already shut down, so the sidecar
                # has seen the close; the socket timeout bounds the thread.
                logger.warning("pizza event-stream reader still running %.0fs after "
                               "shutdown; leaving it to its socket timeout",
                               READER_JOIN_TIMEOUT)
                return
        self.up.close()


class _EventStreamResponse(StreamingResponse):
    """A StreamingResponse that releases its upstream however it ends,
    including a disconnect before the body generator ever started."""

    def __init__(self, stream: _EventStream, content, **kwargs) -> None:
        self._stream = stream
        super().__init__(content, **kwargs)

    async def __call__(self, scope, receive, send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            self._stream.release()   # synchronous and non-blocking: no await to cancel


async def _relay(request: Request, up: _Upstream, forms: tuple[bytes, ...],
                 stream: _EventStream | None = None):
    """Relay an event stream until it ends, the browser leaves, or the bearer shows up.

    The browser is checked between chunks and at least every half second; when
    it is gone, or on any error or cancellation, the upstream socket is shut
    down, which also ends the reader thread. A bearer split across chunks is
    never partly sent: bytes that could begin it are held until the next chunk
    decides, and are dropped if the stream ends or the bearer completes.
    """
    stream = stream or _EventStream(up)
    pending = b""
    queue: asyncio.Queue[bytes] = asyncio.Queue()
    stream.start_reader(asyncio.get_running_loop(), queue)
    try:
        while True:
            try:
                chunk = await asyncio.wait_for(queue.get(), timeout=0.5)
            except TimeoutError:
                if await request.is_disconnected():
                    return
                continue
            if not chunk:
                return   # held bytes, if any, are a bearer prefix: dropped, never sent
            buf = pending + chunk
            if forms and _leaks(buf, forms):
                return   # never relay the bearer; ending the stream is the safe failure
            held = _held_suffix(buf, forms) if forms else 0
            out, pending = (buf[:-held], buf[-held:]) if held else (buf, b"")
            if not out:
                continue
            yield out
            if await request.is_disconnected():
                return
    finally:
        stream.release()


async def _request_body(request: Request) -> bytes | None:
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > MAX_REQUEST_BODY:
        return None
    chunks, size = [], 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > MAX_REQUEST_BODY:
            return None
        chunks.append(chunk)
    return b"".join(chunks)


@router.api_route("/ui", methods=["GET", "HEAD"], include_in_schema=False)
def ui_redirect() -> RedirectResponse:
    return RedirectResponse("ui/", status_code=307)


@router.api_route("/ui/{path:path}", methods=PROXY_METHODS, include_in_schema=False)
async def ui_proxy(request: Request, path: str = "") -> Response:
    raw = (request.scope.get("raw_path") or request.url.path.encode()).decode("latin-1")
    query = (request.scope.get("query_string") or b"").decode("latin-1")
    raw_path = raw.split("?", 1)[0]
    try:
        rest = canonical_tail(raw_path)
        target = upstream_target(raw_path, query) if rest is not None else None
    except (UnicodeDecodeError, ValueError):
        rest = target = None
    if rest is None or target is None:
        return _error(400, "invalid Pizza Bot path")
    method = request.method

    # Reserved, decided on the decoded tail: the sidecar routes on the decoded
    # path, so every spelling of it lands here and never upstream.
    if rest == CONFIG_PATH:
        if method not in ("GET", "HEAD"):
            return _error(405, "pizza-config.js is read-only")
        config = browser_config(request)
        return Response(config if method == "GET" else b"", media_type="text/javascript",
                        headers={"Cache-Control": "no-store", **_security()})

    body = await _request_body(request)
    if body is None:
        return _error(413, "request body too large for the Pizza Bot proxy")
    headers = forward_headers(list(request.headers.items()))
    token = await run_in_threadpool(sidecar_token)
    if token:
        headers["authorization"] = f"Bearer {token}"
    forms = _token_forms(token)

    try:
        up = await run_in_threadpool(_open, method, target, body or None, headers)
    except (OSError, http.client.HTTPException, ValueError):
        return _error(502, "Pizza Bot sidecar is unreachable")
    resp = up.resp

    status = resp.status
    if 300 <= status < 400 and status != 304:
        up.close()
        return _error(502, "Pizza Bot sidecar answered with a redirect; not followed")

    kept = {k.lower(): v for k, v in resp.getheaders() if k.lower() in _KEEP_RESPONSE}
    if forms and _headers_leak(kept, forms):
        up.close()
        return _error(502, "Pizza Bot response withheld: it carried the sidecar credential")
    media = _media_type(kept.get("content-type", ""))

    if media == "text/event-stream":
        if up.sock is not None:
            with contextlib.suppress(OSError):
                up.sock.settimeout(STREAM_IDLE_TIMEOUT)
        stream = _EventStream(up)
        return _EventStreamResponse(stream, _relay(request, up, forms, stream),
                                    status_code=status,
                                    headers={**kept, "Cache-Control": "no-cache", **_security()})

    try:
        data = await run_in_threadpool(_read_capped, resp)
    except (OSError, ValueError, http.client.HTTPException):
        data = None
    finally:
        up.close()
    if data is None:
        return _error(502, "Pizza Bot response too large or interrupted")
    if forms and _leaks(data, forms):
        # Fail closed: whatever path produced it, the bearer never reaches the browser.
        return _error(502, "Pizza Bot response withheld: it carried the sidecar credential")

    nonce = None
    security = _security()
    if not media:
        kept["content-type"] = "application/octet-stream"
    elif not _active_allowed(rest, media):
        # e.g. an HTML, XML or SVG attachment: a download, never a document on our origin
        kept["content-type"] = "application/octet-stream"
        kept["content-disposition"] = "attachment"
        security["Content-Security-Policy"] = "sandbox; default-src 'none'"
    elif media == "text/html" and status == 200:
        nonce = secrets.token_urlsafe(16)
        data = rewrite_index(data.decode("utf-8", "replace"), nonce).encode("utf-8")
        kept.pop("etag", None)
        kept.pop("last-modified", None)
        security = _security(nonce)
    headers_out = {**kept, **security}
    if method == "HEAD" or status in (204, 304):
        return Response(status_code=status, headers=headers_out)
    return Response(data, status_code=status, headers=headers_out)
