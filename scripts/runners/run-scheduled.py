#!/usr/bin/env python3
"""run-scheduled.py <job-id> <script> [timeout-sec] - run a scheduled job the way
the scheduler would.

Called by the dashboard's Run button on a job, on Windows (and on POSIX when no
run-scheduled.sh exists), always as ``<dashboard python> run-scheduled.py ...``.
Scaffolded by bin/init-ecosystem from the dashboard repo's scripts/runners/.
Standard library only.

<script> lives in ``$DASHBOARD_AGENTS_DIR/scripts/`` and is started by type,
chosen explicitly per platform (see job_command):
  .py   this Python, on every platform
  .ps1  PowerShell (pwsh, else Windows PowerShell), on every platform
  .sh   POSIX only: run directly when executable, else through bash. On Windows
        it is REFUSED with exit 126 - a shell script is not a Win32 program;
        give the job a .py or .ps1 script instead.
  other run directly (an executable, or a .cmd/.bat/.exe on Windows)

The run is recorded through the dashboard's bin/record-run.py when found
(``$DASHBOARD_DIR``, default ``~/agent-dashboard``). The timeout kills the job
and exits 124 either way; otherwise the exit code is the job's.
"""

from __future__ import annotations

import contextlib
import os
import shutil
import signal
import subprocess
import sys
from pathlib import Path

TIMEOUT_EXIT = 124
NOT_RUNNABLE_EXIT = 126


class NotRunnable(Exception):
    """The script cannot run on this platform; the message says what would."""


def job_command(script: Path, windows: bool = os.name == "nt") -> list[str]:
    """argv for ``script`` on this platform. Never a shell string."""
    suffix = script.suffix.lower()
    if suffix == ".py":
        return [sys.executable, str(script)]
    if suffix == ".ps1":
        shell = shutil.which("pwsh") or shutil.which("powershell")
        if shell is None:
            raise NotRunnable(f"{script.name} needs PowerShell (pwsh or powershell) on PATH")
        return [shell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                "-File", str(script)]
    if windows:
        if suffix == ".sh":
            raise NotRunnable(
                f"{script.name} is a shell script and does not run natively on Windows; "
                f"point the job at {script.stem}.py or {script.stem}.ps1 instead")
        return [str(script)]
    if os.access(script, os.X_OK):
        return [str(script)]
    return ["bash", str(script)]


class _Stopped(Exception):
    """SIGTERM/SIGHUP arrived while the command ran; its whole tree is killed."""


def _kill_tree(proc: subprocess.Popen) -> None:
    """Kill ``proc`` and every descendant, then reap it.

    The command was started as the leader of its own process group (POSIX) or
    of a new process group (Windows), so the group IS the tree: a grandchild
    the command forked (``sleep 60 &``) dies with it instead of outliving the
    timeout. ``taskkill /T`` walks the tree by parent pid on Windows.
    """
    if os.name == "nt":
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
    else:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, signal.SIGKILL)
    with contextlib.suppress(OSError):
        proc.kill()
    proc.wait()


def run_tree(cmd: list[str], timeout: float | None, **kwargs) -> int:
    """``subprocess.run(cmd, timeout=...).returncode`` that kills the whole tree.

    Raises ``subprocess.TimeoutExpired`` after killing it, like ``run``. A
    SIGTERM/SIGHUP to this process, or Ctrl+C, also takes the tree down first:
    the command lives in its own group, so the terminal no longer reaches it.
    """
    if os.name == "nt":
        kwargs["creationflags"] = (kwargs.get("creationflags", 0)
                                   | subprocess.CREATE_NEW_PROCESS_GROUP)
    else:
        kwargs["start_new_session"] = True
    proc = subprocess.Popen(cmd, **kwargs)

    def _stop(signum, frame):  # noqa: ARG001
        raise _Stopped

    previous = {}
    if os.name != "nt":
        for sig in (signal.SIGTERM, signal.SIGHUP):
            with contextlib.suppress(ValueError, OSError):   # ValueError: not main thread
                previous[sig] = signal.signal(sig, _stop)
    try:
        return proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill_tree(proc)
        raise
    except (KeyboardInterrupt, _Stopped):
        _kill_tree(proc)
        return 130
    finally:
        for sig, handler in previous.items():
            with contextlib.suppress(ValueError, OSError):
                signal.signal(sig, handler)


def state_dir(agents_dir: str) -> str:
    """Where runs are RECORDED: the dashboard's writable state root.

    ``DASHBOARD_STATE_DIR`` when the dashboard (or the operator) set it, else the
    legacy ``agents-state`` sibling of the agents dir - the same rule as the
    dashboard's ``Settings.state_root``, so a recorded run lands in the runs.db
    the dashboard reads, and the observed agents dir is never written.
    """
    explicit = os.environ.get("DASHBOARD_STATE_DIR")
    if explicit:
        return str(Path(explicit).expanduser())
    return str(Path(agents_dir).parent / "agents-state")


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print("usage: run-scheduled.py <job-id> <script> [timeout-sec]", file=sys.stderr)
        return 2
    job, script_name = argv[0], argv[1]
    timeout = float(argv[2]) if len(argv) > 2 else 1800.0
    agents_dir = os.environ.get("DASHBOARD_AGENTS_DIR") or str(Path.home() / ".kiro" / "agents")
    script = Path(agents_dir) / "scripts" / script_name
    if not script.is_file():
        print(f"run-scheduled.py: job script not found: {script}", file=sys.stderr)
        return 127
    try:
        cmd = job_command(script)
    except NotRunnable as e:
        print(f"run-scheduled.py: {e}", file=sys.stderr)
        return NOT_RUNNABLE_EXIT
    dashboard_dir = Path(os.environ.get("DASHBOARD_DIR") or Path.home() / "agent-dashboard")
    recorder = dashboard_dir / "bin" / "record-run.py"
    if recorder.is_file():
        return subprocess.run(
            [sys.executable, str(recorder), "--timeout", f"{timeout:g}", job, *cmd],
            env={**os.environ, "AGENTS_DIR": state_dir(agents_dir)}).returncode
    try:
        code = run_tree(cmd, timeout)
    except subprocess.TimeoutExpired:
        return TIMEOUT_EXIT  # run_tree already killed the job's whole process tree
    return 128 - code if code < 0 else code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
