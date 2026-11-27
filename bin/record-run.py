#!/usr/bin/env python3
"""record-run.py - run any command and record it in the dashboard's runs.db.

The stdlib-only, cross-platform twin of ``bin/record-run`` (bash + sqlite3 CLI).
Same contract, so a run recorded by either one is indistinguishable:

    python record-run.py [--timeout SEC] <job-id> <command> [args...]

* database ``$AGENTS_DIR/runs.db`` (default ``~/.kiro/agents``), table ``runs``
  with the exact schema of bin/record-run and the dashboard's Datastore;
* log ``$AGENTS_DIR/logs/<job-id>-<YYYY-MM-DD>.log``, appended, with the same
  start/end marker lines; the command's stdout and stderr go to that log;
* status ``success`` on exit 0, ``failed`` otherwise;
* exit code = the command's exit code. A command killed by a signal (POSIX)
  maps to 128+N, like a shell. ``--timeout`` kills the command AND every
  process it started (its process group; ``taskkill /T`` on Windows) after SEC
  seconds and exits 124, GNU ``timeout``'s convention.

argv is passed as a list straight to the OS (no shell), so nothing in it is
ever interpreted. Runs on Windows, macOS and Linux with any Python 3.9+.
"""

from __future__ import annotations

import contextlib
import os
import signal
import sqlite3
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

USAGE = "usage: record-run.py [--timeout SEC] <job-id> <command> [args...]"
SCHEMA = ("CREATE TABLE IF NOT EXISTS runs (id INTEGER PRIMARY KEY AUTOINCREMENT, "
          "job_id TEXT, started_at TEXT, duration_sec INTEGER, status TEXT, "
          "exit_code INTEGER, log_path TEXT)")
TIMEOUT_EXIT = 124
NOT_FOUND_EXIT = 127


def _stamp() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def parse(argv: list[str]) -> tuple[float | None, str, list[str]]:
    timeout = None
    if argv[:1] == ["--timeout"]:
        if len(argv) < 2:
            raise SystemExit(USAGE)
        try:
            timeout = float(argv[1])
        except ValueError:
            raise SystemExit(f"record-run.py: --timeout needs seconds, got {argv[1]!r}") from None
        argv = argv[2:]
    if len(argv) < 2:
        raise SystemExit(USAGE)
    return timeout, argv[0], argv[1:]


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


def run(job_id: str, cmd: list[str], timeout: float | None, agents_dir: Path) -> int:
    log_dir = agents_dir / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    log = log_dir / f"{job_id}-{datetime.now():%Y-%m-%d}.log"
    started_at, t0 = _stamp(), time.monotonic()
    with log.open("a", encoding="utf-8") as lf:
        lf.write(f"[{started_at}] === record-run start: job={job_id} cmd={' '.join(cmd)} ===\n")
        lf.flush()
        try:
            code = run_tree(cmd, timeout, stdout=lf, stderr=subprocess.STDOUT,
                            stdin=subprocess.DEVNULL)
        except subprocess.TimeoutExpired:
            # run_tree already killed the whole process tree and reaped the child
            lf.write(f"[{_stamp()}] record-run: timed out after {timeout:g}s, killed\n")
            code = TIMEOUT_EXIT
        except OSError as e:
            lf.write(f"[{_stamp()}] record-run: cannot start {cmd[0]!r}: {e}\n")
            code = NOT_FOUND_EXIT
        if code < 0:
            code = 128 - code
        duration = int(time.monotonic() - t0)
        status = "success" if code == 0 else "failed"
        lf.write(f"[{_stamp()}] === record-run end: exit={code} status={status} "
                 f"duration={duration}s ===\n")
    conn = sqlite3.connect(agents_dir / "runs.db")
    try:
        conn.execute(SCHEMA)
        conn.execute(
            "INSERT INTO runs (job_id, started_at, duration_sec, status, exit_code, log_path) "
            "VALUES (?,?,?,?,?,?)",
            (job_id, started_at, duration, status, code, f"logs/{log.name}"))
        conn.commit()
    finally:
        conn.close()
    return code


def main(argv: list[str]) -> int:
    timeout, job_id, cmd = parse(argv)
    agents_dir = Path(os.environ.get("AGENTS_DIR") or Path.home() / ".kiro" / "agents")
    return run(job_id, cmd, timeout, agents_dir)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
