"""The CI workflow keeps least privilege and never runs fork code with secrets."""

from __future__ import annotations

import re

from .conftest import REPO_ROOT

WORKFLOW = REPO_ROOT / ".github" / "workflows" / "ci.yml"


def test_workflow_token_is_read_only():
    text = WORKFLOW.read_text(encoding="utf-8")
    block = re.search(r"^permissions:\n((?:[ \t]+.*\n)+)", text, re.MULTILINE)
    assert block, "a top-level permissions block is required"
    assert [ln.strip() for ln in block.group(1).splitlines() if ln.strip()] == ["contents: read"]
    # no job widens it back
    assert not re.search(r"^[ \t]+permissions:", text, re.MULTILINE)


def test_pull_requests_use_the_unprivileged_trigger():
    lines = [ln for ln in WORKFLOW.read_text(encoding="utf-8").splitlines()
             if not ln.lstrip().startswith("#")]
    code = "\n".join(lines)
    assert re.search(r"^[ \t]+pull_request:", code, re.MULTILINE)
    assert "pull_request_target" not in code
