"""The SPA under /api/ui/: the only path the KiroCrew HTTP proxy can serve it on.

The gateway forwards browser /apps/<name>/api/<path> to backend /api/<path>, so
these tests sign targets under /api/ui/ exactly as it would, with independent
code and with the installed gateway signer.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from dashboard.main import SPA_CSP

from .conftest import direct_client
from .test_request_gate import (
    KIROCREW_PROXY_AUTH,
    MARKER,
    PROXY_BASE,
    TRAVERSALS,
    _app,
    _gateway_headers,
    _signed,
    dist,  # noqa: F401 - fixture
    secret_env,  # noqa: F401 - fixture
)

SHELL = """<!doctype html><html><head>
<link rel="icon" type="image/svg+xml" href="./favicon.svg" />
<script type="module" crossorigin src="./assets/index-1.js"></script>
<link rel="stylesheet" crossorigin href="./assets/index-1.css">
</head><body><div id="root"></div></body></html>"""


@pytest.fixture()
def vite_dist(dist):  # noqa: F811 - pytest fixture injection
    """The gate suite's dist (traversal bait included) with a base './' shell."""
    (dist / "index.html").write_text(SHELL, encoding="utf-8")
    (dist / "assets" / "index-1.js").write_text("BOOT", encoding="utf-8")
    (dist / "help").mkdir()
    (dist / "help" / "overview.png").write_bytes(b"\x89PNG")
    return dist


@pytest.fixture()
def proxied(vite_dist, ecosystem, secret_env) -> TestClient:  # noqa: F811
    return TestClient(_app(ecosystem), base_url=PROXY_BASE)


def _assert_security(headers) -> None:
    assert headers["content-security-policy"] == SPA_CSP
    assert headers["x-content-type-options"] == "nosniff"
    assert headers["referrer-policy"] == "same-origin"
    assert "access-control-allow-origin" not in headers


def test_csp_is_the_strict_one() -> None:
    directives = dict(d.strip().split(" ", 1) for d in SPA_CSP.split(";"))
    assert directives["default-src"] == "'self'"
    assert directives["script-src"] == "'self'"
    assert directives["connect-src"] == "'self'"
    assert directives["object-src"] == "'none'" and directives["base-uri"] == "'none'"
    assert directives["frame-ancestors"] == "'self'"
    assert "unsafe-eval" not in SPA_CSP


@pytest.mark.parametrize(("path", "prefix"), [
    ("/api/ui/", "./"), ("/api/ui/logs", "./"), ("/api/ui/agent/alpha-agent", "../"),
    ("/api/ui/agent/alpha-agent/", "../../"), ("/api/ui/index.html", "./"),
])
def test_proxied_shell_points_back_at_the_mount(proxied, path, prefix):
    r = proxied.get(path, headers=_signed("GET", path))
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/html")
    assert r.headers["cache-control"] == "no-cache"
    assert f'src="{prefix}assets/index-1.js"' in r.text
    assert f'href="{prefix}favicon.svg"' in r.text
    _assert_security(r.headers)


def test_proxied_assets_and_extras(proxied):
    for path, body in (("/api/ui/assets/index-1.js", "BOOT"),
                       ("/api/ui/favicon.svg", "<svg>FAV</svg>")):
        r = proxied.get(path, headers=_signed("GET", path))
        assert r.status_code == 200 and r.text == body, path
        _assert_security(r.headers)
    chunk = "/api/ui/assets/index-1.js"
    asset = proxied.get(chunk, headers=_signed("GET", chunk))
    assert "immutable" in asset.headers["cache-control"]
    help_png = "/api/ui/help/overview.png"
    assert proxied.get(help_png, headers=_signed("GET", help_png)).content == b"\x89PNG"


def test_missing_chunk_is_404_not_html(proxied):
    path = "/api/ui/assets/nope-1.js"
    r = proxied.get(path, headers=_signed("GET", path))
    assert r.status_code == 404 and "<html" not in r.text


def test_proxied_ui_requires_the_signature(proxied):
    path = "/api/ui/"
    assert proxied.get(path).status_code == 403
    forged = {"Host": "localhost:7780", "Origin": "http://localhost:7780"}
    assert proxied.get(path, headers=forged).status_code == 403
    assert proxied.get(path, headers=_signed("GET", "/api/ui/x")).status_code == 401
    assert proxied.get(path, headers=_signed("GET", path)).status_code == 200    # control


def test_traversal_under_the_ui_mount(proxied):
    control = "/api/ui/favicon.svg"
    assert "FAV" in proxied.get(control, headers=_signed("GET", control)).text
    for t in TRAVERSALS:
        path = "/api/ui" + t
        r = proxied.get(path, headers=_signed("GET", path))
        assert MARKER not in r.text, path


def test_mount_without_slash_redirects_relatively(vite_dist, ecosystem):
    r = direct_client(_app(ecosystem), follow_redirects=False).get("/api/ui")
    assert r.status_code == 307 and r.headers["location"] == "ui/"


def test_standalone_root_still_absolute_with_headers(vite_dist, ecosystem):
    c = direct_client(_app(ecosystem))
    for path in ("/", "/agent/alpha-agent", "/logs"):
        r = c.get(path)
        assert 'src="/assets/index-1.js"' in r.text, path
        _assert_security(r.headers)
    asset = c.get("/assets/index-1.js")
    assert asset.text == "BOOT"
    _assert_security(asset.headers)
    # the same SPA under /api/ui/ works standalone too
    assert 'src="./assets/index-1.js"' in c.get("/api/ui/").text


def test_api_routes_are_not_shadowed_by_the_ui_mount(proxied):
    path = "/api/queue"
    r = proxied.get(path, headers=_signed("GET", path))
    assert r.status_code == 200 and r.headers["content-type"].startswith("application/json")


@pytest.fixture()
def finite_log(ecosystem, monkeypatch):
    """A log the stream tails for a bounded number of ticks, then loses.

    The real generator never ends on a live file, and TestClient buffers the
    whole body, so the clock is replaced: each tick is instant and the file
    disappears after enough idle ticks to require one keepalive.
    """
    from dashboard import streams

    log = ecosystem.log_dir / "alpha.log"
    log.write_text("hello\n", encoding="utf-8")
    ticks = {"n": 0}

    async def tick(_seconds):
        ticks["n"] += 1
        if ticks["n"] > streams.KEEPALIVE_SEC + 1 and log.exists():
            log.unlink()

    monkeypatch.setattr(streams.asyncio, "sleep", tick)
    return log


def test_proxied_log_stream_alias(proxied, finite_log):
    path = "/api/logs/stream/alpha.log"
    r = proxied.get(path, headers=_signed("GET", path))
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/event-stream")
    events = r.text.split("\n\n")
    assert events[0] == "data: hello"
    # a quiet log still speaks before the gateway's 60 s idle cut
    assert ": keepalive" in events


def test_standalone_log_stream_path_still_served(vite_dist, ecosystem, finite_log):
    r = direct_client(_app(ecosystem)).get("/logs/stream/alpha.log")
    assert r.headers["content-type"].startswith("text/event-stream")
    assert r.text.startswith("data: hello\n\n")


@pytest.mark.skipif(not KIROCREW_PROXY_AUTH, reason="KiroCrew 0.13.1.2 not installed")
def test_installed_gateway_signer_serves_the_ui(proxied):
    for path in ("/api/ui/", "/api/ui/agent/alpha-agent", "/api/ui/assets/index-1.js"):
        r = proxied.get(path, headers=_gateway_headers("GET", path))
        assert r.status_code == 200, path
        _assert_security(r.headers)
