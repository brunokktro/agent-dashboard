"""Verifier for requests the KiroCrew gateway forwards to this backend.

Vendored, stdlib only, from ``kiro_crew/apps/proxy_auth.py`` (KiroCrew 0.13.1.2).
It is copied rather than imported on purpose: the dashboard also runs standalone,
where no ``kiro_crew`` package exists, and a backend must never depend on the
runtime of the process it is verifying. ``tests/test_request_gate.py`` pins this
copy against the gateway's own signer when that file is installed.

The gateway signs each forwarded request with the per-app secret it injects as
``KIROCREW_PROXY_SECRET``::

    X-KiroCrew-Proxy-Nonce: <32 lowercase hex>
    X-KiroCrew-Proxy-V2: <ts>:<hmac_sha256(secret,
                             "v2:<ts>:<nonce>:<method>:<target>:<sha256(body)>")>

and, because ``app.json`` sets ``backend.signedPrincipal``::

    X-KiroCrew-Principal: <base64url canonical JSON claim>.<hmac over the claim and the request>

``<target>`` is the raw, percent-encoded request-target as it went on the wire,
query string included. Each verifier consumes its value once through a
:class:`ReplayCache` that lives as long as the app.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import threading
import time
from dataclasses import dataclass
from typing import Any

SECRET_ENV = "KIROCREW_PROXY_SECRET"
MAX_SKEW_SECONDS = 60

PROXY_V1_HEADER = "x-kirocrew-proxy"
PROXY_V2_HEADER = "x-kirocrew-proxy-v2"
PROXY_NONCE_HEADER = "x-kirocrew-proxy-nonce"
PRINCIPAL_HEADER = "x-kirocrew-principal"
PROXY_HEADERS = frozenset({PROXY_V1_HEADER, PROXY_V2_HEADER, PROXY_NONCE_HEADER,
                           PRINCIPAL_HEADER})

PRINCIPAL_OWNER_SESSION = "owner-session"
_PRINCIPAL_KINDS = frozenset({PRINCIPAL_OWNER_SESSION, "app-token", "agent-tool", "none"})
_PRINCIPAL_KEYS = frozenset({"version", "kind", "ownerId", "issuedAt", "requestId"})
_PRINCIPAL_DOMAIN = "kirocrew-proxy-principal-v1"
_MAX_PRINCIPAL_HEADER_BYTES = 4096
_MAX_OWNER_ID_LENGTH = 256
_MAX_TS_DIGITS = 12
_REQUEST_ID_LENGTH = 32


def proxy_secret() -> str:
    """The per-app secret the gateway injected at spawn; empty when standalone."""
    return os.environ.get(SECRET_ENV, "")


# ── child processes ─────────────────────────────────────────────────────────
# Not part of the vendored verifier: the dashboard's own rule for everything it
# spawns (Run buttons, pipe chains, terminals). The proxy secret IS this
# backend's authentication - with it a child mints owner-session writes against
# our loopback port - so no child ever inherits it, nor anything derived from it.
_CHILD_STRIP = frozenset({SECRET_ENV, "KIROCREW_GATEWAY_ORIGIN_PROOF"})
_HOST_PREFIXES = ("KIROCREW_", "KIRO_CREW_")
_CREDENTIAL_WORDS = ("SECRET", "TOKEN", "PROOF", "PASSWORD", "CREDENTIAL", "PRIVATE", "KEY")
# Gateway-auth HEADER names as a CGI-style env would carry them (HTTP_X_KIROCREW_...).
_HEADER_MARKERS = ("X_KIROCREW_", "KIROCREW_PROXY", "KIROCREW_PRINCIPAL")


def _gateway_credential(name: str) -> bool:
    upper = name.upper()
    if upper in _CHILD_STRIP or any(m in upper for m in _HEADER_MARKERS):
        return True
    return upper.startswith(_HOST_PREFIXES) and any(w in upper for w in _CREDENTIAL_WORDS)


def child_env(base: dict[str, str] | None = None, **extra: str) -> dict[str, str]:
    """The environment for ANY process this backend starts: ``base`` (default
    ``os.environ``) plus ``extra``, minus every gateway credential.

    Strips the proxy secret, the origin proof derived from it, any host-injected
    ``KIROCREW_*`` credential, gateway-auth header names, and any variable whose
    VALUE is the proxy secret under another name. ``extra`` is applied first, so
    a caller cannot reintroduce a credential either.
    """
    env = dict(os.environ if base is None else base)
    env.update(extra)
    secret = (base or os.environ).get(SECRET_ENV, "") or proxy_secret()
    return {k: v for k, v in env.items()
            if not _gateway_credential(k) and not (secret and secret in v)}


class ReplayCache:
    """Accept each id once until its freshness window closes.

    Full means refuse, never evict: evicting a live id would make it replayable.
    """

    def __init__(self, *, max_entries: int = 4096) -> None:
        self._max = max_entries
        self._seen: dict[str, float] = {}
        self._lock = threading.Lock()

    def accept(self, key: str, *, expires_at: float, now: float) -> bool:
        with self._lock:
            for old in [k for k, exp in self._seen.items() if exp < now]:
                del self._seen[old]
            if key in self._seen or len(self._seen) >= self._max:
                return False
            self._seen[key] = expires_at
            return True


@dataclass(frozen=True)
class PrincipalClaim:
    kind: str
    owner_id: str
    issued_at: int
    request_id: str


def _is_request_id(value: Any) -> bool:
    return (isinstance(value, str) and len(value) == _REQUEST_ID_LENGTH
            and all(c in "0123456789abcdef" for c in value))


def _same(expected: str, given: str) -> bool:
    # Bytes, never str: compare_digest raises on a non-ASCII str, and ``given`` is
    # attacker-chosen header text. surrogatepass keeps a lone surrogate comparable.
    return hmac.compare_digest(expected.encode("utf-8", "surrogatepass"),
                               given.encode("utf-8", "surrogatepass"))


def _fresh(ts: int, clock: float) -> bool:
    return clock - MAX_SKEW_SECONDS <= ts <= clock + MAX_SKEW_SECONDS


def _hmac_hex(key: str, message: str) -> str:
    return hmac.new(key.encode("utf-8"), message.encode("utf-8"), hashlib.sha256).hexdigest()


def verify_request_v2(header_value: str | None, nonce: str | None, *, method: str, target: str,
                      body: bytes, replay_cache: ReplayCache, secret: str | None = None,
                      now: float | None = None) -> bool:
    """Verify and consume one ``X-KiroCrew-Proxy-V2`` signature and its nonce."""
    key = proxy_secret() if secret is None else secret
    if not key or not header_value or not nonce or not _is_request_id(nonce):
        return False
    ts_str, _, signature = header_value.partition(":")
    if not (ts_str.isascii() and ts_str.isdigit()) or len(ts_str) > _MAX_TS_DIGITS:
        return False
    if not signature:
        return False
    ts = int(ts_str)
    clock = time.time() if now is None else now
    if not _fresh(ts, clock):
        return False
    body_hash = hashlib.sha256(body or b"").hexdigest()
    expected = _hmac_hex(key, f"v2:{ts_str}:{nonce}:{method}:{target}:{body_hash}")
    if not _same(expected, signature):
        return False
    return replay_cache.accept(nonce, expires_at=ts + MAX_SKEW_SECONDS, now=clock)


def _decode_claim(encoded: str) -> PrincipalClaim | None:
    try:
        raw = base64.b64decode(encoded + "=" * (-len(encoded) % 4), altchars=b"-_",
                               validate=True)
        payload = json.loads(raw)
    except (ValueError, UnicodeError):
        return None
    if not isinstance(payload, dict) or set(payload) != _PRINCIPAL_KEYS:
        return None
    kind, owner = payload["kind"], payload["ownerId"]
    issued, request_id = payload["issuedAt"], payload["requestId"]
    if payload["version"] != 1 or not isinstance(kind, str) or kind not in _PRINCIPAL_KINDS:
        return None
    if isinstance(issued, bool) or not isinstance(issued, int):
        return None
    if not isinstance(owner, str) or len(owner) > _MAX_OWNER_ID_LENGTH:
        return None
    if any(ord(c) < 32 or ord(c) == 127 for c in owner):
        return None
    # only an owner session names an owner
    if (kind == PRINCIPAL_OWNER_SESSION) != bool(owner):
        return None
    if not _is_request_id(request_id):
        return None
    return PrincipalClaim(kind=kind, owner_id=owner, issued_at=issued, request_id=request_id)


def verify_principal(header_value: str | None, *, method: str, target: str, body: bytes,
                     replay_cache: ReplayCache, secret: str | None = None,
                     now: float | None = None) -> PrincipalClaim | None:
    """Verify and consume one ``X-KiroCrew-Principal`` value; ``None`` when not valid."""
    key = proxy_secret() if secret is None else secret
    if not key or not header_value or "." not in header_value:
        return None
    if len(header_value.encode("utf-8", "surrogatepass")) > _MAX_PRINCIPAL_HEADER_BYTES:
        return None
    encoded, _, signature = header_value.rpartition(".")
    if not encoded or not signature:
        return None
    claim = _decode_claim(encoded)
    if claim is None:
        return None
    clock = time.time() if now is None else now
    if not _fresh(claim.issued_at, clock):
        return None
    message = "\n".join((_PRINCIPAL_DOMAIN, str(claim.issued_at), method, target,
                         hashlib.sha256(body or b"").hexdigest(), encoded))
    if not _same(_hmac_hex(key, message), signature):
        return None
    if not replay_cache.accept(claim.request_id,
                               expires_at=claim.issued_at + MAX_SKEW_SECONDS, now=clock):
        return None
    return claim
