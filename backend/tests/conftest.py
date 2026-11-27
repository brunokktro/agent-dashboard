"""Fixtures: a REAL miniature agent ecosystem in a temp dir.

Philosophy (ported from the futebol-alcance suite): no MagicMock for data
sources - real SQLite, real queue files, real markdown specs. Mocks mask
type errors and schema drift; real artifacts catch them.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from dashboard.config import Settings, get_settings
from dashboard.datastore import Datastore
from dashboard.main import create_app

# Anchored to the current run, NOT a fixed calendar date. `observability.heatmap`
# filters on a RELATIVE window (`datetime.now() - 30 days`), so a hardcoded NOW
# ages out silently: pinned at 2026-08-06, the 25h/26h runs fell outside the
# window on 2026-09-05 - exactly 30 days later - and test_observability_heatmap
# began failing with no code change. A fixture that shares neither the code's
# clock nor its window is a time bomb, so the anchor moves with the run.
NOW = datetime.now().replace(microsecond=0)


def make_run(conn, job_id: str, status: str = "success", *,
             hours_ago: float = 1, duration: int = 60, exit_code: int = 0):
    started = (NOW - timedelta(hours=hours_ago)).strftime("%Y-%m-%d %H:%M:%S")
    conn.execute(
        "INSERT INTO runs (job_id, started_at, duration_sec, status, exit_code, log_path) "
        "VALUES (?,?,?,?,?,?)",
        (job_id, started, duration, status, exit_code, f"logs/{job_id}.log"))


@pytest.fixture()
def ecosystem(tmp_path: Path) -> Settings:
    """Temp agents dir with runs.db, queue, schedule, locks and 2 agent specs."""
    agents = tmp_path / "agents"
    # Runtime state (runs.db, logs, locks, queue) lives in the agents-state
    # sibling, matching Settings' derived paths; specs/scripts stay in agents/.
    state = tmp_path / "agents-state"
    (agents / "scripts").mkdir(parents=True)
    (state / "logs").mkdir(parents=True)
    (state / "locks").mkdir(parents=True)
    for st in ("pending", "running", "done", "failed"):
        (state / "queue" / st).mkdir(parents=True)

    # agent specs (frontmatter with name => detected; without => ignored)
    (agents / "alpha-agent.md").write_text(
        "---\nname: alpha-agent\ndescription: First test agent\n---\n# Alpha\n", encoding="utf-8")
    (agents / "beta-agent.md").write_text(
        "---\nname: beta-agent\ndescription: Second test agent\n---\n# Beta\n", encoding="utf-8")
    (agents / "README.md").write_text("# not an agent, no frontmatter\n", encoding="utf-8")

    # schedule
    (agents / "scripts" / "schedule.json").write_text(json.dumps({
        "version": 1, "jobs": [
            {"id": "alpha-agent-morning", "script": "alpha.sh", "cron": "0 8 * * 1-5",
             "timeout_sec": 600, "enabled": True},
            {"id": "beta-agent", "script": "beta.sh", "cron": "0 12 * * *",
             "timeout_sec": 300, "enabled": True},
        ]}), encoding="utf-8")

    # runs.db with the real schema used by the supervisor
    conn = sqlite3.connect(state / "runs.db")
    conn.execute(
        "CREATE TABLE runs (id INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT, "
        "started_at TEXT, duration_sec INTEGER, status TEXT, exit_code INTEGER, log_path TEXT)")
    make_run(conn, "alpha-agent-morning", "success", hours_ago=2)
    make_run(conn, "alpha-agent-morning", "failed", hours_ago=26, exit_code=1)
    make_run(conn, "beta-agent", "success", hours_ago=1)
    make_run(conn, "beta-agent", "success", hours_ago=25)
    conn.commit()
    conn.close()

    # one queue item per state
    for st, extra in (("pending", {}), ("failed", {"result": "boom"}),
                      ("done", {"completedAt": NOW.isoformat()})):
        item = {"id": f"item-{st}", "agent": "alpha-agent", "input": "do something",
                "created": (NOW - timedelta(hours=1)).isoformat(), "status": st, **extra}
        (state / "queue" / st / f"item-{st}.json").write_text(json.dumps(item), encoding="utf-8")

    return Settings(agents_dir=agents, supervisor_service="")


@pytest.fixture()
def store(ecosystem: Settings) -> Datastore:
    return Datastore(ecosystem)


# A direct, same-origin browser session on the default local allowlist. The
# client is pointed at it explicitly: Starlette's default "testserver" host is
# not ours and must stay refused, never be added to the allowlist for tests.
BASE_URL = "http://localhost:7780"


def platform_runner(stem: str) -> str:
    """File name of the runner the dashboard selects on THIS platform when only
    one exists: ``<stem>.sh`` on POSIX, ``<stem>.py`` on Windows (api._runner_command)."""
    from dashboard import api
    return f"{stem}.py" if api._WINDOWS else f"{stem}.sh"


def direct_client(app, **kwargs) -> TestClient:
    """TestClient for a direct local request that writes like the SPA does."""
    return TestClient(app, base_url=BASE_URL, headers={"origin": BASE_URL}, **kwargs)


@pytest.fixture()
def client(ecosystem: Settings):
    app = create_app()
    app.dependency_overrides[get_settings] = lambda: ecosystem
    return direct_client(app)


REPO_ROOT = Path(__file__).resolve().parents[2]
RUNNER_TEMPLATES = REPO_ROOT / "scripts" / "runners"

_FAKE_CLI = '''\
import json, os, sys
from pathlib import Path
Path(os.environ["FAKE_CLI_CAPTURE"]).write_text(json.dumps(
    {"argv": sys.argv[1:], "pid": os.getpid(), "ppid": os.getppid()}))
print("fixture-agent output: deterministic")
sys.exit(int(os.environ.get("FAKE_CLI_EXIT", "0")))
'''


def fake_kiro_cli(bin_dir: Path) -> Path:
    """A deterministic ``kiro-cli`` on every OS, found by shutil.which via PATH.

    The behavior is one Python file. The launcher is what each platform resolves
    a bare command name to: an executable sh shim on POSIX, a ``.cmd`` (PATHEXT)
    on Windows. It records argv/pid/ppid to $FAKE_CLI_CAPTURE, prints one line
    and exits $FAKE_CLI_EXIT.
    """
    import stat
    import sys

    bin_dir.mkdir(parents=True, exist_ok=True)
    body = bin_dir / "fake_kiro_cli.py"
    body.write_text(_FAKE_CLI, encoding="utf-8")
    if sys.platform == "win32":
        launcher = bin_dir / "kiro-cli.cmd"
        launcher.write_text(f'@"{sys.executable}" "{body}" %*\r\n@exit /b %ERRORLEVEL%\r\n',
                            encoding="utf-8")
    else:
        launcher = bin_dir / "kiro-cli"
        launcher.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{body}" "$@"\n',
                            encoding="utf-8")
        launcher.chmod(launcher.stat().st_mode | stat.S_IEXEC)
    return launcher


def install_python_runners(scripts_dir: Path) -> None:
    """Copy the runner templates exactly as bin/init-ecosystem --runners does."""
    import shutil
    scripts_dir.mkdir(parents=True, exist_ok=True)
    for f in ("run-agent.py", "run-scheduled.py"):
        shutil.copyfile(RUNNER_TEMPLATES / f, scripts_dir / f)


def pid_running(pid: int) -> bool:
    """True while ``pid`` is a live (not exited) process, on either platform."""
    import os
    import sys
    if sys.platform == "win32":
        import ctypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        h = k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return False
        try:
            code = ctypes.c_ulong()
            k32.GetExitCodeProcess(h, ctypes.byref(code))
            return code.value == 259  # STILL_ACTIVE
        finally:
            k32.CloseHandle(h)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    import subprocess
    state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)],
                           capture_output=True, text=True).stdout.strip()
    return bool(state) and not state.startswith("Z")
