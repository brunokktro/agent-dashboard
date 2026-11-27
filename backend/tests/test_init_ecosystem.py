"""Contract tests for the runner templates scaffolded by bin/init-ecosystem.

Real artifacts, no mocks: the script is actually executed against a temp
ecosystem, and the scaffolded runner is invoked exactly the way the dashboard
invokes it (see api.py trigger_agent), with a fake kiro-cli capturing argv.
"""

from __future__ import annotations

import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
INIT_ECOSYSTEM = REPO_ROOT / "bin" / "init-ecosystem"

# init-ecosystem and the .sh runners it writes are bash. On Windows the Python
# runner templates it copies are executed directly instead (test_runners.py).
pytestmark = pytest.mark.skipif(sys.platform == "win32", reason=(
    "POSIX scaffolding contract: bin/init-ecosystem and run-agent.sh are bash; the Python "
    "runner templates it copies are covered on Windows by test_runners.py"))


@pytest.fixture()
def scaffolded(tmp_path: Path) -> Path:
    """Run bin/init-ecosystem --runners against a temp agents dir."""
    agents = tmp_path / "agents"
    agents.mkdir()
    r = subprocess.run(
        [str(INIT_ECOSYSTEM), "--runners"],
        env={**os.environ, "DASHBOARD_AGENTS_DIR": str(agents)},
        capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    runner = agents / "scripts" / "run-agent.sh"
    assert runner.is_file(), "init-ecosystem did not scaffold run-agent.sh"
    return agents


def _fake_kiro_cli(bin_dir: Path, capture: Path) -> None:
    """A kiro-cli that records its argv, one arg per line."""
    fake = bin_dir / "kiro-cli"
    fake.write_text(
        "#!/usr/bin/env bash\n"
        f'printf "%s\\n" "$@" > "{capture}"\n', encoding="utf-8")
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)


def test_scaffolded_runner_does_not_duplicate_no_interactive(scaffolded, tmp_path):
    """Regression (field report): the dashboard's Run button calls
    ``run-agent.sh <name> run --no-interactive`` (api.py trigger_agent, and
    the documented contract in README 'Runner scripts'). The scaffolded
    template ALSO hardcodes ``--no-interactive`` on its RUN line and forwards
    ``"$@"``, so kiro-cli received the flag twice and aborted with
    ``error: the argument '--no-interactive' cannot be used multiple times``.
    The template must pass the flag exactly once."""
    bin_dir = tmp_path / "fakebin"
    bin_dir.mkdir()
    capture = tmp_path / "argv.txt"
    _fake_kiro_cli(bin_dir, capture)

    runner = scaffolded / "scripts" / "run-agent.sh"
    r = subprocess.run(
        # exact invocation shape used by api.py trigger_agent
        [str(runner), "alpha-agent", "run", "--no-interactive"],
        env={**os.environ,
             "PATH": f"{bin_dir}:{os.environ['PATH']}",
             "DASHBOARD_AGENTS_DIR": str(scaffolded),
             # point at an empty dir so record-run is absent and the runner
             # execs the RUN command directly (the unrecorded path)
             "DASHBOARD_DIR": str(tmp_path / "no-dashboard"),
             "AGENT_CLI_NAME": "alpha-cli-name"},
        capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    assert capture.exists(), "kiro-cli was never invoked"

    argv = capture.read_text(encoding="utf-8").splitlines()
    assert argv.count("--no-interactive") == 1, argv
    # the rest of the contract still holds
    assert argv[:3] == ["chat", "--agent", "alpha-cli-name"], argv
    assert "run" in argv, argv


def test_scaffolded_runner_is_non_interactive_even_without_caller_flags(scaffolded, tmp_path):
    """Manual invocation (``run-agent.sh <name>``) must stay non-interactive:
    the runner wraps unattended ad-hoc runs, never a live session."""
    bin_dir = tmp_path / "fakebin"
    bin_dir.mkdir()
    capture = tmp_path / "argv.txt"
    _fake_kiro_cli(bin_dir, capture)

    runner = scaffolded / "scripts" / "run-agent.sh"
    r = subprocess.run(
        [str(runner), "alpha-agent"],
        env={**os.environ,
             "PATH": f"{bin_dir}:{os.environ['PATH']}",
             "DASHBOARD_AGENTS_DIR": str(scaffolded),
             "DASHBOARD_DIR": str(tmp_path / "no-dashboard")},
        capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    argv = capture.read_text(encoding="utf-8").splitlines()
    assert argv.count("--no-interactive") == 1, argv


def test_scaffolds_both_runner_families_verbatim(scaffolded):
    """The .py family is a byte-for-byte copy of scripts/runners - the files the
    suite executes on every OS - so what Windows runs is what was tested."""
    for f in ("run-agent.py", "run-scheduled.py"):
        assert (scaffolded / "scripts" / f).read_bytes() == \
            (REPO_ROOT / "scripts" / "runners" / f).read_bytes(), f
    assert (scaffolded / "scripts" / "run-scheduled.sh").is_file()


def test_rerun_never_overwrites_either_family(scaffolded):
    edited = {f: f"# my edit to {f}\n" for f in
              ("run-agent.sh", "run-scheduled.sh", "run-agent.py", "run-scheduled.py")}
    for f, body in edited.items():
        (scaffolded / "scripts" / f).write_text(body, encoding="utf-8")
    r = subprocess.run([str(INIT_ECOSYSTEM), "--runners"],
                       env={**os.environ, "DASHBOARD_AGENTS_DIR": str(scaffolded)},
                       capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    for f, body in edited.items():
        assert (scaffolded / "scripts" / f).read_text(encoding="utf-8") == body, f
        assert f"KEPT    scripts/{f}" in r.stdout


@pytest.mark.skipif(not __import__("shutil").which("sqlite3"),
                    reason="bin/record-run needs sqlite3")
@pytest.mark.parametrize("explicit", [False, True], ids=["legacy-sibling", "explicit-state"])
def test_scaffolded_sh_runners_record_into_the_state_root(scaffolded, tmp_path, explicit):
    """Parity with the Python runners: the row lands where the dashboard reads."""
    import sqlite3

    agents = scaffolded
    (agents / "scripts" / "job.sh").write_text("#!/bin/sh\necho ran\nexit 3\n", encoding="utf-8")
    (agents / "scripts" / "job.sh").chmod(0o755)
    state = tmp_path / ("private-state" if explicit else "agents-state")
    env = {**os.environ, "DASHBOARD_AGENTS_DIR": str(agents), "DASHBOARD_DIR": str(REPO_ROOT)}
    env.pop("DASHBOARD_STATE_DIR", None)
    if explicit:
        env["DASHBOARD_STATE_DIR"] = str(state)
    r = subprocess.run([str(agents / "scripts" / "run-scheduled.sh"), "job", "job.sh", "30"],
                       env=env, capture_output=True, text=True, timeout=60)
    assert r.returncode == 3, r.stderr
    conn = sqlite3.connect(state / "runs.db")
    assert conn.execute("SELECT job_id, exit_code FROM runs").fetchall() == [("job", 3)]
    conn.close()
    assert not (agents / "runs.db").exists()
