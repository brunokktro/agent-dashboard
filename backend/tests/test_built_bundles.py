"""The BUILT bundles a release ships: relative, same-origin and credential-free.

Build output is not tracked on main (the release branch carries it), so these
run against whatever ``npm run build`` last produced and skip when nothing was built.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
FRONTEND = ROOT / "frontend" / "dist"
UI = ROOT / "ui" / "dist" / "index.mjs"
# What must never be compiled into a bundle: the sidecar's token or its config
# shape, and any loopback URL with a port the browser would be sent to. A bare
# ``http://localhost`` is react-router's placeholder base for URL parsing, not
# a destination, so the port is what makes it a target.
FORBIDDEN = re.compile(r"apiToken|__PIZZA_CONFIG__|https?://(?:127\.0\.0\.1|localhost):\d+")


def _texts(paths):
    for path in paths:
        yield path, path.read_text(encoding="utf-8", errors="replace")


@pytest.mark.skipif(not (FRONTEND / "index.html").is_file(), reason="frontend not built")
def test_frontend_shell_uses_relative_asset_urls():
    shell = (FRONTEND / "index.html").read_text(encoding="utf-8")
    refs = re.findall(r'\s(?:src|href)="([^"]+)"', shell)
    assert refs, "control: the shell references its bundle"
    assert all(r.startswith("./") for r in refs), refs


@pytest.mark.skipif(not (FRONTEND / "index.html").is_file(), reason="frontend not built")
def test_frontend_bundle_has_no_token_and_no_loopback_url():
    files = [p for p in FRONTEND.rglob("*") if p.suffix in {".js", ".css", ".html", ".mjs"}]
    assert any(p.suffix == ".js" for p in files), "control: JS chunks exist"
    for path, text in _texts(files):
        assert not FORBIDDEN.search(text), path
    # control: the pattern does fire on what it is meant to catch
    assert FORBIDDEN.search('fetch("http://127.0.0.1:7782/threads")')


@pytest.mark.skipif(not UI.is_file(), reason="ui wrapper not built")
def test_ui_wrapper_frames_the_gateway_path_only():
    text = UI.read_text(encoding="utf-8")
    assert "/apps/agent-dashboard/api/ui/" in text
    assert not FORBIDDEN.search(text)
    assert "127.0.0.1" not in text
