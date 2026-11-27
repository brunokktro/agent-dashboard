#!/usr/bin/env python3
"""run-agent.py <agent-name> [args...] - one ad-hoc run of an agent.

Called by the dashboard's Run button on Windows (and on POSIX when no
run-agent.sh exists), always as ``<dashboard python> run-agent.py ...``, so it
needs neither an exec bit nor a shebang. Scaffolded by bin/init-ecosystem from
the dashboard repo's scripts/runners/: adapt RUN below to whatever actually runs
your agents. Standard library only.

Contract (README 'Runner scripts'):
* argv ``<agent-name> run --no-interactive``; <agent-name> is the dashboard
  identity (filename stem) and keys the run in runs.db;
* env AGENT_CLI_NAME, when set, is the name kiro-cli resolves ``--agent`` by;
* the run is recorded through the dashboard's bin/record-run.py when found
  (``$DASHBOARD_DIR``, default ``~/agent-dashboard``), else it runs unrecorded;
* it is recorded into ``$DASHBOARD_STATE_DIR`` (default: the ``agents-state``
  sibling of ``$DASHBOARD_AGENTS_DIR``), the runs.db the dashboard reads;
* exit code = the agent's exit code.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path


def build_run(agent: str, args: list[str]) -> list[str]:
    """The agent command. RUN already forces --no-interactive, and the Run button
    ALSO passes it; kiro-cli rejects the flag twice, so it is dropped from args."""
    forwarded = [a for a in args if a != "--no-interactive"]
    cli_name = os.environ.get("AGENT_CLI_NAME") or agent
    return ["kiro-cli", "chat", "--agent", cli_name, "--no-interactive", *forwarded]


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
    if not argv:
        print("usage: run-agent.py <agent-name> [args...]", file=sys.stderr)
        return 2
    agent, run = argv[0], build_run(argv[0], argv[1:])
    exe = shutil.which(run[0])
    if exe is None:
        print(f"run-agent.py: {run[0]!r} not found on PATH. Install it, or edit "
              f"build_run() in {Path(__file__).resolve()} for your agent runtime.",
              file=sys.stderr)
        return 127
    run[0] = exe
    agents_dir = os.environ.get("DASHBOARD_AGENTS_DIR") or str(Path.home() / ".kiro" / "agents")
    dashboard_dir = Path(os.environ.get("DASHBOARD_DIR") or Path.home() / "agent-dashboard")
    recorder = dashboard_dir / "bin" / "record-run.py"
    if recorder.is_file():
        return subprocess.run([sys.executable, str(recorder), agent, *run],
                              env={**os.environ, "AGENTS_DIR": state_dir(agents_dir)}).returncode
    print(f"note: {recorder} not found - running unrecorded (set DASHBOARD_DIR)",
          file=sys.stderr)
    code = subprocess.run(run).returncode
    return 128 - code if code < 0 else code  # killed by signal N -> 128+N, like a shell


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
