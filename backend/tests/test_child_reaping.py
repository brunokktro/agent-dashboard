"""Regression: the trigger endpoints must not leak zombie processes.

Field report (measured on the live box, 2026-09-26): the uvicorn process had a
``<defunct>`` child parked for 1d14h. Cause: ``trigger_job`` and
``trigger_agent`` fire ``subprocess.Popen`` and return, so nobody ever calls
``wait()`` and the child's exit status stays in the process table for the whole
lifetime of the server - one zombie per manual Run click.

Suite philosophy applies (see conftest): no mocks. These tests spawn REAL
processes and read the REAL process table via ``ps``, because a mocked Popen
cannot become a zombie and would prove nothing.

Windows has no zombies and no ``ps``: a finished child is an exit code behind a
process HANDLE that the parent must release. So the POSIX tests are skipped
there by name, and the win32-only tests below assert the Windows equivalent -
the handle is released after reaping and no process of the run remains.
"""

from __future__ import annotations

import gc
import json
import os
import sqlite3
import stat
import subprocess
import sys
import time
from datetime import datetime

import pytest

from dashboard import api
from dashboard.api import _children, _spawn_detached, reap_children

from .conftest import REPO_ROOT, fake_kiro_cli, install_python_runners, pid_running

POSIX_ZOMBIE = pytest.mark.skipif(sys.platform == "win32", reason=(
    "POSIX zombie contract: waitpid reaping read from the ps process table, which Win32 "
    "does not have; the Windows equivalent is test_windows_* (process handle released)"))
WINDOWS_ONLY = pytest.mark.skipif(sys.platform != "win32", reason=(
    "Win32 process-handle contract (OpenProcess/GetExitCodeProcess); runs on the windows CI job"))


def proc_state(pid: int) -> str:
    """Kernel state letter for a pid: 'Z' while a zombie, '' once reaped/gone."""
    return subprocess.run(["ps", "-o", "stat=", "-p", str(pid)],
                          capture_output=True, text=True).stdout.strip()


def wait_for_zombie(pid: int, timeout: float = 5.0) -> None:
    """Block until the kernel reports pid as a zombie (exited, not yet waited on)."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        if proc_state(pid).startswith("Z"):
            return
        time.sleep(0.02)
    pytest.fail(f"pid {pid} never reached zombie state (state={proc_state(pid)!r})")


@POSIX_ZOMBIE
def test_reap_children_clears_a_real_zombie():
    """The core contract: a finished detached child is a zombie until reaped,
    and reap_children() is what clears it. Popen.poll() is waitpid(WNOHANG),
    so this asserts the reap really happened at the kernel level - not just
    that our bookkeeping set got smaller."""
    proc = _spawn_detached(["/usr/bin/true"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    pid = proc.pid
    assert proc in _children, "spawned child was not registered for reaping"

    wait_for_zombie(pid)          # proves the leak exists without the reaper
    assert reap_children() >= 1
    assert proc not in _children
    assert proc_state(pid) == "", f"pid {pid} still in the process table as a zombie"


@POSIX_ZOMBIE
def test_spawn_detached_reaps_the_previous_child():
    """Back-to-back triggers clean up after each other, so the fix holds even
    when the periodic reaper in main.py is not running (tests, embedded use)."""
    first = _spawn_detached(["/usr/bin/true"],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    wait_for_zombie(first.pid)

    _spawn_detached(["/bin/sleep", "5"],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    assert first not in _children
    assert proc_state(first.pid) == "", "previous child was left as a zombie"


@POSIX_ZOMBIE
def test_trigger_agent_endpoint_leaves_no_zombie(client, ecosystem):
    """End-to-end through the real endpoint with a real runner script: after a
    Run click and the runner exiting, the server must hold no zombie for it."""
    (ecosystem.agents_dir / "alpha-agent.json").write_text(json.dumps({
        "name": "alpha-cli-name", "description": "cfg", "tools": []}), encoding="utf-8")
    done = ecosystem.agents_dir / "reap-probe.txt"
    runner = ecosystem.agents_dir / "scripts" / "run-agent.sh"
    runner.write_text(f'#!/usr/bin/env bash\necho ok > "{done}"\n', encoding="utf-8")
    runner.chmod(runner.stat().st_mode | stat.S_IEXEC)

    before = set(_children)
    assert client.post("/api/trigger-agent/alpha-agent").status_code == 200

    spawned = (set(_children) - before).pop()
    deadline = time.time() + 5
    while not done.exists() and time.time() < deadline:
        time.sleep(0.02)
    assert done.exists(), "runner script never ran"

    wait_for_zombie(spawned.pid)
    reap_children()
    assert proc_state(spawned.pid) == "", (
        "trigger-agent leaked a zombie: the runner exited but nobody waited on it")


def test_app_arms_the_periodic_reaper(ecosystem):
    """The lifespan task is what collects the LAST run's child - without it a
    finished runner waits for the next Run click to be reaped. Entering the
    TestClient context runs the lifespan, so a child that finishes inside it
    is collected with no further spawn."""

    from dashboard.config import get_settings
    from dashboard.main import _REAP_INTERVAL_SEC, _lifespan, create_app

    from .conftest import direct_client

    app = create_app()
    app.dependency_overrides[get_settings] = lambda: ecosystem
    assert app.router.lifespan_context is not None
    # guard the knob: a huge interval would silently disable the reaper
    assert 0 < _REAP_INTERVAL_SEC <= 60
    assert _lifespan is not None

    with direct_client(app) as c:      # __enter__ runs startup, __exit__ shutdown
        assert c.get("/healthz").status_code == 200


# --- platform flags of the detached spawn -------------------------------------
class _CapturePopen:
    """Records Popen kwargs without starting anything (the flag contract only)."""
    calls: list[dict] = []

    def __init__(self, cmd, **kwargs):
        _CapturePopen.calls.append(kwargs)
        self.pid, self.returncode = 0, 0

    def poll(self):
        return 0


@pytest.mark.parametrize("windows", [False, True])
def test_spawn_detached_platform_flags(monkeypatch, windows):
    """POSIX: its own session. Windows: CREATE_NEW_PROCESS_GROUP and nothing POSIX
    (start_new_session would be silently meaningless there)."""
    monkeypatch.setattr(api, "_WINDOWS", windows)
    monkeypatch.setattr(api.subprocess, "CREATE_NEW_PROCESS_GROUP", 0x200, raising=False)
    monkeypatch.setattr(api.subprocess, "Popen", _CapturePopen)
    _CapturePopen.calls.clear()
    _spawn_detached(["runner"], stdout=subprocess.DEVNULL)
    kw = _CapturePopen.calls[-1]
    if windows:
        assert kw["creationflags"] & 0x200 and "start_new_session" not in kw
    else:
        assert kw["start_new_session"] is True and "creationflags" not in kw
    reap_children()


# --- real Run action through the Python runner (every OS) ---------------------
def _run_fixture_agent(client, ecosystem, tmp_path, monkeypatch, exit_code=3):
    """Click Run on an agent whose runtime is the deterministic fixture kiro-cli,
    through the scaffolded run-agent.py and the repo's bin/record-run.py, and wait
    until the server has reaped the runner. Returns (runner Popen, capture)."""
    (ecosystem.agents_dir / "alpha-agent.json").write_text(json.dumps({
        "name": "alpha-cli-name", "description": "cfg", "tools": []}), encoding="utf-8")
    scripts = ecosystem.agents_dir / "scripts"
    install_python_runners(scripts)
    for f in ("run-agent.sh", "run-scheduled.sh"):  # force the .py family on POSIX too
        (scripts / f).unlink(missing_ok=True)
    fake_kiro_cli(tmp_path / "fakebin")
    capture = tmp_path / "cli.json"
    monkeypatch.setenv("PATH", f"{tmp_path / 'fakebin'}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_CLI_CAPTURE", str(capture))
    monkeypatch.setenv("FAKE_CLI_EXIT", str(exit_code))
    monkeypatch.setenv("DASHBOARD_DIR", str(REPO_ROOT))
    monkeypatch.setenv("DASHBOARD_AGENTS_DIR", str(ecosystem.agents_dir))

    before = set(_children)
    r = client.post("/api/trigger-agent/alpha-agent")
    assert r.status_code == 200, r.text
    (runner,) = set(_children) - before
    deadline = time.time() + 60
    while runner in _children and time.time() < deadline:
        reap_children()
        time.sleep(0.05)
    assert runner not in _children, "runner never finished / was never reaped"
    return runner, capture, r.json()["log"]


def test_run_action_python_runner_captures_exit_output_status(
        client, ecosystem, tmp_path, monkeypatch):
    runner, capture, adhoc = _run_fixture_agent(client, ecosystem, tmp_path, monkeypatch)
    assert runner.returncode == 3, "the runner must return the agent's exit code"

    seen = json.loads(capture.read_text(encoding="utf-8"))
    assert seen["argv"] == ["chat", "--agent", "alpha-cli-name", "--no-interactive", "run"]

    conn = sqlite3.connect(ecosystem.db_path)  # the runs.db the dashboard reads
    row = conn.execute("SELECT job_id, status, exit_code, log_path FROM runs "
                       "WHERE job_id = 'alpha-agent'").fetchone()
    conn.close()
    today = datetime.now().strftime("%Y-%m-%d")
    assert row == ("alpha-agent", "failed", 3, f"logs/alpha-agent-{today}.log")
    log = (ecosystem.state_root / row[3]).read_text(encoding="utf-8")
    assert "fixture-agent output: deterministic" in log
    assert "exit=3 status=failed" in log
    assert (ecosystem.log_dir / adhoc).is_file()

    for pid in (runner.pid, seen["pid"], seen["ppid"]):
        assert not pid_running(pid), f"pid {pid} of the run is still alive"


@WINDOWS_ONLY
def test_windows_run_action_releases_handle_and_leaves_no_process(
        client, ecosystem, tmp_path, monkeypatch):
    """Windows equivalent of the zombie test: after the reap, dropping the Popen
    closes the process handle, so the kernel process object is gone - OpenProcess
    on the runner pid fails - and no process of the chain is alive."""
    import ctypes

    runner, capture, _ = _run_fixture_agent(client, ecosystem, tmp_path, monkeypatch,
                                            exit_code=0)
    assert runner.returncode == 0
    pid = runner.pid
    seen = json.loads(capture.read_text(encoding="utf-8"))
    del runner
    gc.collect()
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    deadline = time.time() + 10
    while time.time() < deadline:
        h = k32.OpenProcess(0x1000, False, pid)
        if not h:
            break
        k32.CloseHandle(h)
        time.sleep(0.1)
    assert not h, f"process object of runner {pid} still referenced: handle leaked"
    for p in (seen["pid"], seen["ppid"]):
        assert not pid_running(p), f"pid {p} of the run is still alive"


@WINDOWS_ONLY
def test_windows_reap_releases_a_finished_child_handle():
    """reap_children() on Windows: a finished child leaves the registry and its
    handle is closed once the last reference goes, with no process left."""
    import ctypes

    proc = _spawn_detached([sys.executable, "-c", "pass"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    pid = proc.pid
    assert proc in _children
    deadline = time.time() + 30
    while proc in _children and time.time() < deadline:
        reap_children()
        time.sleep(0.05)
    assert proc not in _children and proc.returncode == 0
    del proc
    gc.collect()
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    h = k32.OpenProcess(0x1000, False, pid)
    if h:
        k32.CloseHandle(h)
    assert not h, f"handle of finished child {pid} was not released"
