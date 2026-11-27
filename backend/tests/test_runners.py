"""Contract tests for the stdlib Python runners (issue #9), executed on EVERY OS.

The files under test are the templates bin/init-ecosystem copies verbatim
(scripts/runners/*.py) and the repo's bin/record-run.py. They run as real
processes through this interpreter - the exact way the dashboard invokes them -
against a deterministic fixture kiro-cli. No mocks for the run itself.
"""

from __future__ import annotations

import importlib.util
import os
import sqlite3
import subprocess
import sys
from datetime import datetime
from pathlib import Path

import pytest

from .conftest import REPO_ROOT, RUNNER_TEMPLATES, fake_kiro_cli, install_python_runners

RECORDER = REPO_ROOT / "bin" / "record-run.py"


@pytest.fixture()
def eco(tmp_path: Path) -> dict:
    agents = tmp_path / "agents"
    install_python_runners(agents / "scripts")
    fake_kiro_cli(tmp_path / "fakebin")
    capture = tmp_path / "cli.json"
    env = {**os.environ,
           "PATH": f"{tmp_path / 'fakebin'}{os.pathsep}{os.environ['PATH']}",
           "DASHBOARD_AGENTS_DIR": str(agents),
           "DASHBOARD_DIR": str(tmp_path / "no-dashboard"),  # unrecorded by default
           "FAKE_CLI_CAPTURE": str(capture)}
    env.pop("AGENT_CLI_NAME", None)
    env.pop("DASHBOARD_STATE_DIR", None)
    # Runs are recorded in the state root, the legacy agents-state sibling by default.
    return {"agents": agents, "state": tmp_path / "agents-state", "env": env,
            "capture": capture, "tmp": tmp_path}


def _run(script: str, args: list[str], env: dict, **kw) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(script), *args], env=env, capture_output=True,
                          text=True, timeout=60, **kw)


def _argv(eco) -> list[str]:
    import json
    return json.loads(eco["capture"].read_text(encoding="utf-8"))["argv"]


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), RUNNER_TEMPLATES / name)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# --- run-agent.py -------------------------------------------------------------
def test_python_runner_receives_cli_name_via_env(eco):
    """Exact Run-button shape; --no-interactive passed once; AGENT_CLI_NAME wins."""
    r = _run(eco["agents"] / "scripts" / "run-agent.py",
             ["alpha-agent", "run", "--no-interactive"],
             {**eco["env"], "AGENT_CLI_NAME": "alpha-cli-name"})
    assert r.returncode == 0, r.stderr
    assert _argv(eco) == ["chat", "--agent", "alpha-cli-name", "--no-interactive", "run"]


def test_python_runner_is_non_interactive_without_caller_flags(eco):
    r = _run(eco["agents"] / "scripts" / "run-agent.py", ["alpha-agent"], eco["env"])
    assert r.returncode == 0, r.stderr
    assert _argv(eco) == ["chat", "--agent", "alpha-agent", "--no-interactive"]


def test_python_runner_records_through_record_run_and_returns_exit_code(eco):
    env = {**eco["env"], "DASHBOARD_DIR": str(REPO_ROOT), "FAKE_CLI_EXIT": "5"}
    r = _run(eco["agents"] / "scripts" / "run-agent.py", ["alpha-agent", "run"], env)
    assert r.returncode == 5, r.stderr
    conn = sqlite3.connect(eco["state"] / "runs.db")
    rows = conn.execute("SELECT job_id, status, exit_code, log_path FROM runs").fetchall()
    conn.close()
    log_name = f"alpha-agent-{datetime.now():%Y-%m-%d}.log"
    assert rows == [("alpha-agent", "failed", 5, f"logs/{log_name}")]
    assert not (eco["agents"] / "runs.db").exists()   # the observed dir is never written
    log = (eco["state"] / "logs" / log_name).read_text(encoding="utf-8")
    assert "fixture-agent output: deterministic" in log and "exit=5 status=failed" in log


def test_python_runner_names_the_missing_cli(eco):
    env = {**eco["env"], "PATH": str(eco["tmp"] / "empty")}
    r = _run(eco["agents"] / "scripts" / "run-agent.py", ["alpha-agent"], env,
             cwd=eco["tmp"])
    assert r.returncode == 127
    assert "'kiro-cli' not found on PATH" in r.stderr and "build_run()" in r.stderr


# --- run-scheduled.py ---------------------------------------------------------
def _job(eco, name: str, body: str) -> None:
    (eco["agents"] / "scripts" / name).write_text(body, encoding="utf-8")


def test_scheduled_python_job_is_recorded_with_its_exit_code(eco):
    _job(eco, "nightly.py", "print('job ran')\nraise SystemExit(4)\n")
    env = {**eco["env"], "DASHBOARD_DIR": str(REPO_ROOT)}
    r = _run(eco["agents"] / "scripts" / "run-scheduled.py", ["nightly", "nightly.py", "60"], env)
    assert r.returncode == 4, r.stderr
    assert not (eco["agents"] / "runs.db").exists()
    conn = sqlite3.connect(eco["state"] / "runs.db")
    assert conn.execute("SELECT job_id, status, exit_code FROM runs").fetchall() == [
        ("nightly", "failed", 4)]
    conn.close()


def test_scheduled_timeout_kills_the_job_and_exits_124(eco):
    _job(eco, "slow.py", "import time\ntime.sleep(60)\n")
    env = {**eco["env"], "DASHBOARD_DIR": str(REPO_ROOT)}
    r = _run(eco["agents"] / "scripts" / "run-scheduled.py", ["slow", "slow.py", "1"], env)
    assert r.returncode == 124, r.stderr
    conn = sqlite3.connect(eco["state"] / "runs.db")
    assert conn.execute("SELECT status, exit_code FROM runs").fetchall() == [("failed", 124)]
    conn.close()


def test_scheduled_timeout_without_recorder_exits_124(eco):
    _job(eco, "slow.py", "import time\ntime.sleep(60)\n")
    r = _run(eco["agents"] / "scripts" / "run-scheduled.py", ["slow", "slow.py", "1"], eco["env"])
    assert r.returncode == 124, r.stderr


def test_scheduled_missing_script_is_named(eco):
    r = _run(eco["agents"] / "scripts" / "run-scheduled.py", ["x", "nope.py"], eco["env"])
    assert r.returncode == 127 and "nope.py" in r.stderr


@pytest.mark.parametrize("windows", [False, True])
def test_job_command_is_selected_explicitly_by_platform(tmp_path, windows):
    """Simulated platforms, no shell involved: .py always via this Python; .sh on
    Windows is refused naming what would run; on POSIX it runs directly or via bash."""
    mod = _load("run-scheduled.py")
    py, sh = tmp_path / "job.py", tmp_path / "job.sh"
    py.write_text("", encoding="utf-8")
    sh.write_text("", encoding="utf-8")
    assert mod.job_command(py, windows=windows) == [sys.executable, str(py)]
    if windows:
        with pytest.raises(mod.NotRunnable, match=r"job\.py or job\.ps1"):
            mod.job_command(sh, windows=True)
    else:
        expected = [str(sh)] if os.access(sh, os.X_OK) else ["bash", str(sh)]
        assert mod.job_command(sh, windows=False) == expected


@pytest.mark.skipif(sys.platform != "win32", reason=(
    "Win32 contract: run-scheduled.py refuses a .sh job natively (exit 126); POSIX runs it"))
def test_windows_refuses_shell_job_with_exit_126(eco):
    _job(eco, "legacy.sh", "echo hi\n")
    r = _run(eco["agents"] / "scripts" / "run-scheduled.py", ["legacy", "legacy.sh"], eco["env"])
    assert r.returncode == 126 and "legacy.py or legacy.ps1" in r.stderr


# --- record-run.py ------------------------------------------------------------
def test_record_run_schema_matches_the_datastore(tmp_path):
    """Same table, column for column, as the Datastore (and bin/record-run)."""
    from dashboard.config import Settings
    from dashboard.datastore import Datastore

    agents = tmp_path / "rec"
    r = subprocess.run([sys.executable, str(RECORDER), "probe", sys.executable, "-c", "pass"],
                       env={**os.environ, "AGENTS_DIR": str(agents)}, timeout=60)
    assert r.returncode == 0
    s = Settings(agents_dir=tmp_path / "agents", state_dir=tmp_path / "state")
    with Datastore(s).db() as conn:
        ours = [tuple(c) for c in conn.execute("PRAGMA table_info(runs)").fetchall()]
    rec = sqlite3.connect(agents / "runs.db")
    theirs = rec.execute("PRAGMA table_info(runs)").fetchall()
    assert rec.execute("SELECT job_id, status, exit_code FROM runs").fetchall() == [
        ("probe", "success", 0)]
    rec.close()
    assert theirs == ours


def test_record_run_never_interprets_argv(tmp_path):
    """argv goes to the OS as a list: shell metacharacters arrive literally."""
    agents = tmp_path / "rec"
    probe = "import sys; print('ARG=' + sys.argv[1])"
    payload = "a; echo injected && $(whoami) | x"
    r = subprocess.run([sys.executable, str(RECORDER), "lit", sys.executable, "-c", probe,
                        payload], env={**os.environ, "AGENTS_DIR": str(agents)}, timeout=60)
    assert r.returncode == 0
    log = next((agents / "logs").iterdir()).read_text(encoding="utf-8")
    assert f"ARG={payload}" in log and "\ninjected" not in log


@pytest.mark.skipif(sys.platform == "win32", reason=(
    "POSIX parity check: bin/record-run is the bash + sqlite3 CLI recorder"))
def test_bash_and_python_recorders_write_identical_rows(tmp_path):
    import shutil
    if shutil.which("sqlite3") is None:
        pytest.skip("bin/record-run needs the sqlite3 CLI, absent on this host")
    rows = []
    for tool in ([str(REPO_ROOT / "bin" / "record-run")], [sys.executable, str(RECORDER)]):
        agents = tmp_path / tool[-1].replace(os.sep, "_")
        subprocess.run([*tool, "parity", sys.executable, "-c", "raise SystemExit(2)"],
                       env={**os.environ, "AGENTS_DIR": str(agents)}, timeout=60)
        conn = sqlite3.connect(agents / "runs.db")
        rows.append(conn.execute(
            "SELECT job_id, status, exit_code, log_path FROM runs").fetchall())
        conn.close()
    assert rows[0] == rows[1] == [
        ("parity", "failed", 2, f"logs/parity-{datetime.now():%Y-%m-%d}.log")]
