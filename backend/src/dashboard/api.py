"""API routes. All responses are JSON - the React frontend is the only view layer."""

from __future__ import annotations

import contextlib
import json
import os
import re
import subprocess
import sys
import time
import unicodedata
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Body, Depends, HTTPException, Response
from pydantic import BaseModel

from . import a2a, proxy_auth
from .config import Settings, get_settings
from .datastore import Datastore

router = APIRouter()

# Failed-run alert renders at most this many items; its total and Ack ids are uncapped.
ALERT_ITEMS_LIMIT = 10


def _store(settings: Annotated[Settings, Depends(get_settings)]) -> Datastore:
    return Datastore(settings)

Store = Annotated[Datastore, Depends(_store)]


# --- fire-and-forget children ------------------------------------------------
# The trigger endpoints below launch a runner and return immediately, so nobody
# ever waits on the child. Its exit status then sits in the process table as a
# zombie for the whole lifetime of this uvicorn process - measured on the live
# box: one <defunct> per manual trigger, still parked after 1d14h.
#
# Setting SIGCHLD to SIG_IGN would let the kernel reap them in one line, but it
# is NOT an option here: api_supervisor() below calls subprocess.run and
# subprocess.check_output in this same process, and those would start failing
# with ECHILD. So keep a reference and poll() it instead - Popen.poll() is
# waitpid(WNOHANG), which IS the reap.
_children: set[subprocess.Popen] = set()


def reap_children() -> int:
    """Collect every finished fire-and-forget child. Returns how many were reaped."""
    done = [p for p in _children if p.poll() is not None]
    _children.difference_update(done)
    return len(done)


def _spawn_detached(cmd: list[str], **kwargs) -> subprocess.Popen:
    """Launch a runner detached from this server and register it for reaping.

    POSIX: its own session (``start_new_session``), so a terminal signal to the
    server never reaches the run. Windows has no sessions or POSIX signals; the
    equivalent is a new process group (``CREATE_NEW_PROCESS_GROUP``), which
    keeps a console Ctrl+C on the server away from the child. In both cases the
    Popen is kept and ``poll()``-ed by reap_children(): waitpid on POSIX, exit
    code read on Windows, after which dropping the last reference closes the
    process handle.

    Reaps first: back-to-back triggers then clean up after each other even if
    the periodic reaper in main.py is not running (tests, embedded use). The
    child's env always goes through ``proxy_auth.child_env``.
    """
    reap_children()
    # Never hand a child the gateway credential, whatever env the caller built.
    kwargs["env"] = proxy_auth.child_env(kwargs.get("env"))
    if _WINDOWS:
        kwargs["creationflags"] = (kwargs.get("creationflags", 0)
                                   | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
    else:
        kwargs["start_new_session"] = True
    proc = subprocess.Popen(cmd, **kwargs)
    _children.add(proc)
    return proc


# --- runner selection ---------------------------------------------------------
# The Run buttons delegate to runners the ECOSYSTEM owns. Two families exist:
# the POSIX shell runners (run-agent.sh / run-scheduled.sh) and the stdlib
# Python runners (run-agent.py / run-scheduled.py) scaffolded by
# bin/init-ecosystem. The choice is explicit by platform:
#   * POSIX: the .sh runner when present (existing ecosystems unchanged), else
#     the .py runner through this interpreter.
#   * Windows: ONLY the .py runner, through this interpreter. A .sh file is
#     never handed to CreateProcess - it is not a Win32 executable.
# Python runners are invoked as ``sys.executable <file>``, so no exec bit and
# no shebang are needed on any platform.
_WINDOWS = os.name == "nt"

_RUNNERS = {"agent": "run-agent", "job": "run-scheduled"}


def _runner_command(settings: Settings, kind: str) -> list[str] | None:
    """argv prefix of the runner for ``kind`` on this platform, or None if absent."""
    stem = _RUNNERS[kind]
    sh, py = settings.scripts_dir / f"{stem}.sh", settings.scripts_dir / f"{stem}.py"
    if not _WINDOWS and sh.is_file():
        return [str(sh)]
    if py.is_file():
        return [sys.executable, str(py)]
    return None


_DASHBOARD_DIR = Path(__file__).resolve().parents[3]


def _runner_env(settings: Settings, **extra: str) -> dict[str, str]:
    """Env for a Run-button runner: where to READ (the observed agents dir) and
    where to RECORD (the state root the dashboard reads runs.db from), so a run
    started here shows up here, and the observed dir is never written.

    ``DASHBOARD_DIR`` defaults to this checkout (an operator value wins), so the
    runner finds ``bin/record-run(.py)`` without extra setup.
    """
    base = dict(os.environ)
    base.setdefault("DASHBOARD_DIR", str(_DASHBOARD_DIR))
    return proxy_auth.child_env(base, DASHBOARD_AGENTS_DIR=str(settings.agents_dir),
                                DASHBOARD_STATE_DIR=str(settings.state_root), **extra)


def _runner_missing(settings: Settings, kind: str, what: str) -> HTTPException:
    """503 naming the runner this platform expects - actionable, never opaque."""
    stem = _RUNNERS[kind]
    if _WINDOWS:
        expected = settings.scripts_dir / f"{stem}.py"
        how = (f"On Windows the dashboard runs {stem}.py with its own Python "
               f"({stem}.sh is never executed here)")
    else:
        expected = settings.scripts_dir / f"{stem}.sh"
        how = f"Provide {stem}.sh, or {stem}.py to run it with the dashboard's Python"
    return HTTPException(
        503,
        f"runner script not found: {expected}. {what} are executed by your ecosystem's "
        f"runner (this dashboard only observes). {how}; bin/init-ecosystem --runners "
        "scaffolds both. See README 'Runner scripts' for the expected contract.")


def _runner_capabilities(settings: Settings) -> dict[str, bool]:
    """Which Run actions the observed ecosystem can actually perform.

    Triggering delegates to the ecosystem's runners (see _runner_command); the
    UI uses this to disable a button instead of offering a click that can only
    fail with 503.
    """
    return {
        "run_agent": _runner_command(settings, "agent") is not None,
        "run_job": _runner_command(settings, "job") is not None,
        # False when a toggle/cron edit only changes the dashboard's schedule copy.
        "schedule_edits_reach_runner": (not settings.state_explicit
                                        or settings.schedule_runner_reads_state),
    }


# ── Read endpoints ───────────────────────────────────────────────────
@router.get("/healthz")
def api_health_liveness(settings: Annotated[Settings, Depends(get_settings)]):
    """Liveness probe (supervisors like KiroCrew poll this). Reports the
    effective port - under a managed runtime the port is injected via the
    PORT env var and differs from the configured default.

    Deliberately NOT at ``/health``: that path belongs to the SPA's Health page,
    and registering an API route there made a page reload answer JSON instead of
    the app. ``/healthz`` is the conventional spelling for exactly this reason.
    """
    import os
    port = int(os.environ.get("PORT", settings.port))
    return {"status": "ok", "port": port}


@router.get("/api/apphost")
def api_apphost(settings: Annotated[Settings, Depends(get_settings)]):
    """Same payload as /health, but under /api/ - app-shell proxies (KiroCrew
    forwards /apps/<name>/api/* to /api/*) can only reach /api/ paths, and the
    embedding wrapper needs the effective port to point its iframe."""
    return api_health_liveness(settings)


def _fetch_upstream_version(url: str, timeout: int = 8) -> str:
    """Read the upstream app.json and return its version. Network only.

    Deliberately uses raw.githubusercontent (no rate limit, no token) rather
    than the REST API (60 calls/hour unauthenticated). The trade-off is a CDN
    cache of a few minutes per branch, so a check right after a release can
    still report the previous version - acceptable for an update notice, and
    the reason the button never claims to be authoritative about "now".
    """
    import json as _json
    import urllib.request
    req = urllib.request.Request(url, headers={"User-Agent": "agent-dashboard"})
    with urllib.request.urlopen(req, timeout=timeout) as r:  # noqa: S310 - fixed https host
        return str(_json.loads(r.read()).get("version", "")).strip()


def _newer(latest: str, current: str) -> bool:
    """Is `latest` a newer version than `current`?

    Dependency-free comparison of semver/PEP440-ish strings:
      * numeric release parts first (3.0.1 > 3.0.0);
      * same release, one has no pre-release suffix -> that one wins
        (3.0.0 > 3.0.0-alpha.1);
      * both pre-release -> compare the suffix as (label, numbers), so
        alpha.2 > alpha.1 and beta > alpha. This case matters: a project
        living on -alpha.N would otherwise never see an update.
    """
    import re as _re

    def split(v: str) -> tuple[list[int], str, list[int]]:
        head, _, tail = v.strip().partition("-")
        nums = [int(x) for x in _re.findall(r"\d+", head)] or [0]
        label = "".join(_re.findall(r"[A-Za-z]+", tail))
        tnums = [int(x) for x in _re.findall(r"\d+", tail)]
        return nums, label, tnums

    lnum, llabel, ltnums = split(latest)
    cnum, clabel, ctnums = split(current)
    if lnum != cnum:
        return lnum > cnum
    if not llabel and clabel:      # released beats pre-release
        return True
    if llabel and not clabel:      # pre-release never beats released
        return False
    if llabel != clabel:           # beta > alpha, rc > beta
        return llabel > clabel
    return ltnums > ctnums         # alpha.2 > alpha.1


@router.get("/api/version")
def api_version(response: Response,
                settings: Annotated[Settings, Depends(get_settings)], check: int = 0):
    """Version, and (only when ``check=1``) whether the upstream has a newer one.

    The call to GitHub happens ONLY on an explicit check, so the dashboard makes
    no background network requests. A check that fails is reported as an error -
    never as "up to date", which would be a silent false negative.

    Sends ``no-store``: without it the browser heuristically caches this GET and
    a second click on the button answers from cache without ever asking again -
    a check that silently stops checking is worse than no check.
    """
    response.headers["Cache-Control"] = "no-store"
    from . import __version__
    out: dict[str, object] = {"current": __version__, "latest": None,
                              "update_available": False, "checked": False,
                              "error": None, "repo": settings.upstream_repo,
                              "url": (f"https://github.com/{settings.upstream_repo}"
                                      if settings.upstream_repo else None)}
    if not check:
        return out
    out["checked"] = True
    if not settings.upstream_repo:
        out["error"] = "update check disabled (DASHBOARD_UPSTREAM_REPO is empty)"
        return out
    url = f"https://raw.githubusercontent.com/{settings.upstream_repo}/main/app.json"
    try:
        latest = _fetch_upstream_version(url)
    except Exception as exc:  # noqa: BLE001 - any failure is a failed check, not a verdict
        out["error"] = f"could not reach the upstream repo: {exc}"
        return out
    if not latest:
        out["error"] = "upstream app.json has no version field"
        return out
    out["latest"] = latest
    out["update_available"] = _newer(latest, __version__)
    return out


@router.get("/api/overview")
def api_overview(store: Store, settings: Annotated[Settings, Depends(get_settings)]):
    agents = store.load_agents()
    running = store.active_locks()
    sched = store.load_schedule()
    sync = store.schedule_sync()
    with store.db() as conn:
        day_ago = (datetime.now().timestamp() - 86400)
        day_ago_s = datetime.fromtimestamp(day_ago).strftime("%Y-%m-%d %H:%M:%S")
        total = conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0]
        ok_24h = conn.execute(
            "SELECT COUNT(*) FROM runs WHERE started_at > ? AND status='success'", (day_ago_s,)
        ).fetchone()[0]
        fail_24h = conn.execute(
            "SELECT COUNT(*) FROM runs WHERE started_at > ? AND status='failed'", (day_ago_s,)
        ).fetchone()[0]

        alerts = []
        if sync["diverged"]:
            alerts.append({"type": "warn", "message": sync["warning"]})
        if big := store.big_logs():
            alerts.append({"type": "warn",
                           "message": f"Large log(s): {', '.join(f'{n} ({m}MB)' for n, m in big)}"})
        if running:
            alerts.append({"type": "info", "message": f"Running now: {', '.join(running)}"})
        # No LIMIT here: the alert total and the Ack ids must cover EVERY unacked
        # failure in the window. Only the rendered list is capped.
        failures = conn.execute(
            "SELECT id, job_id, started_at, exit_code, duration_sec, log_path FROM runs "
            "WHERE started_at > ? AND status='failed' ORDER BY id DESC", (day_ago_s,)
        ).fetchall()
        acked = store.load_acked()
        unacked = [dict(f) for f in failures if str(f["id"]) not in acked]
        if unacked:
            message = f"{len(unacked)} failed run(s) in last 24h"
            if len(unacked) > ALERT_ITEMS_LIMIT:
                message += f" (showing latest {ALERT_ITEMS_LIMIT})"
            alerts.append({"type": "fail",
                           "message": message,
                           "items": unacked[:ALERT_ITEMS_LIMIT],
                           "ids": ",".join(str(f["id"]) for f in unacked)})

        def is_running(name: str) -> bool:
            return any(r == name or r.startswith(f"{name}-") for r in running)

        agents_data = []
        for name, info in agents.items():
            stats = store.agent_run_stats(conn, name)
            job = store.job_for_agent(sched, name)
            agents_data.append({
                "name": name, "description": info["description"], "stats": stats,
                "has_config": info["has_config"],
                "cli_name": info["cli_name"],
                "is_running": is_running(name),
                "job": {"id": job["id"], "cron": job["cron"]} if job else None,
            })
        # running first, then most-recent run, then never-ran
        agents_data.sort(key=lambda a: (
            not a["is_running"],
            a["stats"]["total"] == 0,
            -(datetime.fromisoformat(a["stats"]["last"]["started_at"]).timestamp()
              if a["stats"]["last"] and a["stats"]["last"]["started_at"] else 0),
        ))

        schedule = []
        for j in sched.get("jobs", []):
            last = conn.execute(
                "SELECT started_at, status FROM runs WHERE job_id=? ORDER BY id DESC LIMIT 1",
                (j["id"],),
            ).fetchone()
            schedule.append({k: v for k, v in j.items() if k != "script"}
                            | {"last_run": dict(last) if last else None,
                               "is_running": j["id"] in running})

        return {
            "agents": agents_data,
            "metrics": {"total_runs": total, "ok_24h": ok_24h,
                        "fail_24h": fail_24h, "running": running},
            "alerts": alerts,
            "timeline": store.timeline(conn),
            "schedule": schedule,
            "chart": store.daily_chart(conn),
            "capabilities": _runner_capabilities(settings),
            "schedule_sync": sync,
        }


@router.get("/api/agent/{name}")
def api_agent(name: str, store: Store, settings: Annotated[Settings, Depends(get_settings)]):
    agents = store.load_agents()
    if name not in agents:
        raise HTTPException(404, "agent not found")
    info = agents[name]
    sched = store.load_schedule()
    job = store.job_for_agent(sched, name)
    md_path = settings.agents_dir / f"{name}.md"
    data_dir = settings.agents_dir / f"{name}-data"
    with store.db() as conn:
        stats = store.agent_run_stats(conn, name)
        runs = store.runs_for_agent(conn, name)
    md_lines = (len(md_path.read_text(encoding="utf-8", errors="replace").splitlines())
                if md_path.exists() else 0)
    return {
        "info": {
            "name": name,
            "cli_name": info["cli_name"],
            "description": info["description"],
            "md_lines": md_lines,
            "has_json": info["has_config"],
            "data_files": len(list(data_dir.glob("*"))) if data_dir.exists() else 0,
            "deps": settings.agent_deps.get(name, ""),
        },
        "stats": stats,
        "runs": runs,
        "job": ({"id": job["id"], "cron": job["cron"],
                 "timeout_sec": job.get("timeout_sec", 1800)} if job else None),
        "capabilities": _runner_capabilities(settings),
    }


@router.get("/api/queue")
def api_queue(store: Store):
    items = store.load_queue_items(done_within_hours=None)
    return {
        "counts": store.queue_counts(),
        "stuck": store.queue_stuck_items(),
        "items": [{k: v for k, v in i.items() if not k.startswith("_")} for i in items],
    }


@router.get("/api/health")
def api_health(store: Store):
    agents = store.load_agents()
    out = []
    with store.db() as conn:
        for name in sorted(agents):
            s = store.agent_run_stats(conn, name)
            out.append({"name": name, "score": s["score"], "total": s["total"], "ok": s["ok"],
                        "fail": s["fail"], "avg_dur": s["avg_dur"], "trend": s["trend"],
                        "last_run": s["last"]["started_at"] if s["last"] else None})
    # unhealthy first, then worst score
    out.sort(key=lambda a: (a["total"] == 0, a["score"]))
    return {"agents": out}


@router.get("/api/supervisor")
def api_supervisor(store: Store, settings: Annotated[Settings, Depends(get_settings)]):
    status, pid, uptime = "unknown", None, None
    if settings.supervisor_service:
        try:
            result = subprocess.run(["launchctl", "list"], env=proxy_auth.child_env(),
                                    capture_output=True, text=True, timeout=5)
            for line in result.stdout.splitlines():
                if settings.supervisor_service in line:
                    first = line.split()[0]
                    pid = first if first != "-" else None
                    status = "running" if pid else "loaded"
                    break
            else:
                status = "stopped"
        except (OSError, subprocess.SubprocessError):
            status = "unknown"
        if pid:
            with contextlib.suppress(OSError, subprocess.SubprocessError):
                uptime = subprocess.check_output(
                    ["ps", "-o", "etime=", "-p", pid], env=proxy_auth.child_env(),
                    text=True, timeout=5).strip()
    sched = store.load_schedule()
    with store.db() as conn:
        today = datetime.now().strftime("%Y-%m-%d")
        today_runs = conn.execute(
            "SELECT COUNT(*) FROM runs WHERE date(started_at)=?", (today,)).fetchone()[0]
        total_runs = conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0]
        schedule = []
        for j in sched.get("jobs", []):
            last = conn.execute(
                "SELECT started_at, status FROM runs WHERE job_id=? ORDER BY id DESC LIMIT 1",
                (j["id"],)).fetchone()
            schedule.append({**j, "last_run": dict(last) if last else None})
    return {"status": status, "pid": pid, "uptime": uptime,
            "capabilities": _runner_capabilities(settings),
            "schedule_sync": store.schedule_sync(),
            "today_runs": today_runs, "total_runs": total_runs, "schedule": schedule}


@router.get("/api/logs")
def api_logs(store: Store):
    return {"files": store.log_files()}


# ── Actions (JSON in / JSON out) ─────────────────────────────────────
class EnqueueBody(BaseModel):
    agent: str
    input: str
    priority: str = "medium"


@router.post("/api/trigger/{job_id}")
def trigger_job(job_id: str, store: Store, settings: Annotated[Settings, Depends(get_settings)]):
    sched = store.load_schedule()
    job = next((j for j in sched.get("jobs", []) if j["id"] == job_id), None)
    if not job:
        raise HTTPException(404, "job not found")
    runner = _runner_command(settings, "job")
    if runner is None:
        raise _runner_missing(settings, "job", "Scheduled jobs")
    _spawn_detached(
        [*runner, job["id"], job["script"], str(job.get("timeout_sec", 1800))],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=_runner_env(settings))
    return {"ok": True, "agent": store.resolve_agent(job["id"])}


@router.post("/api/trigger-agent/{name}")
def trigger_agent(name: str, store: Store, settings: Annotated[Settings, Depends(get_settings)]):
    agents = store.load_agents()
    if name not in agents:
        raise HTTPException(404, "agent not found")
    stamp = datetime.now().strftime("%Y%m%d-%H%M")
    log_path = settings.log_dir / f"adhoc-{name}-{stamp}.log"
    runner = _runner_command(settings, "agent")
    if runner is None:
        raise _runner_missing(settings, "agent", "Ad-hoc runs")
    # The positional arg stays the filename stem - it is the dashboard
    # identity (record-run keys the run by it). kiro-cli resolves --agent by
    # the config's INTERNAL name, so the resolvable name rides an env var the
    # scaffolded runner consumes as ${AGENT_CLI_NAME:-$AGENT}. Custom runners
    # that ignore it keep working unchanged.
    env = _runner_env(settings, AGENT_CLI_NAME=agents[name]["cli_name"])
    # The log dir is derived state (agents-state/logs) and may not exist yet on a
    # fresh tree - opening the file blind raises FileNotFoundError and surfaces
    # as an opaque 500, the same failure mode the runner-missing guard above
    # exists to prevent.
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("w") as lf:
        _spawn_detached([*runner, name, "run", "--no-interactive"],
                        stdout=lf, stderr=lf, env=env)
    return {"ok": True, "log": log_path.name}


@router.post("/api/alerts/ack")
def ack_alerts(store: Store, ids: Annotated[list[str], Body(embed=True)]):
    acked = store.load_acked()
    acked.update(str(i).strip() for i in ids)
    store.save_acked(acked)
    return {"ok": True, "acked": len(acked)}


@router.post("/api/queue/retry/{item_id}")
def queue_retry(item_id: str, store: Store):
    src = store.find_queue_item("failed", item_id)
    if not src:
        raise HTTPException(404, "item not found in failed")
    item = json.loads(src.read_text())
    item["status"] = "pending"
    item.pop("result", None)
    item.pop("completedAt", None)
    dst = store.queue_item_path("pending", item_id)
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_text(json.dumps(item, indent=2))
    src.unlink()
    return {"ok": True}


@router.post("/api/queue/cancel/{item_id}")
def queue_cancel(item_id: str, store: Store, settings: Annotated[Settings, Depends(get_settings)]):
    """Cancel a PENDING item. Delegates to the canonical ``queue_lifecycle.dashboard_cancel``, which
    claims with the dispatcher's own arbiter and, for an A2A item, settles the queue and its ONE
    terminal ``canceled`` audit event together. Never notifies."""
    src = store.find_queue_item("pending", item_id)
    ident = src.stem if src else Path(item_id).name
    if not ident or ident.startswith("."):
        raise HTTPException(404, "item not found in pending")
    # queue_lifecycle arbitrates the ECOSYSTEM queue and writes the audit under agents_dir.
    # A separate state root is dashboard-private and agents_dir is read-only there.
    lc = None if settings.state_explicit else a2a.lifecycle(settings)
    if lc is None:
        return _cancel_without_lifecycle(src, store)
    audit = a2a.A2APaths(settings).handoffs
    rc, state = lc.dashboard_cancel(settings.queue_dir, settings.lock_dir, ident, audit)
    if rc == lc.CANCEL_OK:
        return {"ok": True, "state": state}
    if rc == lc.CANCEL_TERMINAL and lc.is_canceled(state):
        return {"ok": True, "state": lc.CANCELED, "already": True}  # repeated click: idempotent
    if rc == lc.CANCEL_ABSENT:
        raise HTTPException(404, "item not found in pending")
    if rc == lc.CANCEL_BUSY:
        raise HTTPException(409, "the dispatcher already claimed this item - it is running")
    raise HTTPException(409, f"item is already terminal ({state})")


def _cancel_without_lifecycle(src: Path | None, store: Datastore) -> dict:
    """Fallback for an ecosystem without ``queue_lifecycle.py`` (fresh install, other host).
    Plain items keep working; an A2A item is REFUSED, because canceling it here would leave its
    handoff open in the audit forever (the exact gap fixed on 13/10/2026)."""
    if not src:
        raise HTTPException(404, "item not found in pending")
    item = json.loads(src.read_text())
    if (item.get("params") or {}).get("source") == a2a.A2A_SOURCE:
        raise HTTPException(503, f"{a2a.LIFECYCLE_SCRIPT} not available - refusing to cancel an "
                                 "A2A item without its terminal audit event")
    item.update(status="canceled", result="canceled via dashboard",
                completedAt=datetime.now(UTC).isoformat())
    dst = store.queue_item_path("done", src.stem)
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_text(json.dumps(item, indent=2))
    src.unlink()
    return {"ok": True, "state": "canceled"}


@router.post("/api/queue/enqueue")
def queue_enqueue(body: EnqueueBody, store: Store):
    if not body.agent.strip() or not body.input.strip():
        raise HTTPException(422, "agent and input are required")
    item_id = f"manual-{int(time.time())}-{body.agent.strip()}"
    item = {"id": item_id, "agent": body.agent.strip(), "input": body.input.strip(),
            "priority": body.priority, "created": datetime.now().isoformat(),
            "status": "pending"}
    dst = store.queue_item_path("pending", item_id)
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_text(json.dumps(item, indent=2))
    return {"ok": True, "id": item_id}


EXIT_MEANINGS = {
    1: "generic error - check the log for the failing command",
    2: "shell usage error (bad arguments)",
    124: "TIMEOUT - the run exceeded its timeout_sec and was killed",
    126: "command found but not executable (permissions)",
    127: "command not found (PATH problem in the scheduled environment)",
    130: "interrupted (SIGINT)",
    137: "killed (SIGKILL - possibly out of memory)",
    143: "terminated (SIGTERM)",
}

_ERR_RE = None


@router.get("/api/runs/{run_id}/diagnose")
def diagnose_run(run_id: int, store: Store, settings: Annotated[Settings, Depends(get_settings)]):
    """Failure explanation: the run's own log segment + known-pattern detection."""
    import re as _re
    from datetime import datetime as _dt
    from datetime import timedelta as _td
    with store.db() as conn:
        run = conn.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
    if not run:
        raise HTTPException(404, "run not found")
    run = dict(run)
    exit_code = run.get("exit_code")
    meaning = EXIT_MEANINGS.get(exit_code or 0, "")

    segment: list[str] = []
    log_name = None
    if run.get("log_path"):
        log_name = run["log_path"].split("/")[-1]
        path = settings.log_dir / log_name
        if path.is_file():
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
            # isolate THIS run's window using the [YYYY-MM-DD HH:MM:SS] stamps
            try:
                start = _dt.strptime(run["started_at"], "%Y-%m-%d %H:%M:%S")
                end = start + _td(seconds=(run.get("duration_sec") or 0) + 90)
                stamp = _re.compile(r"^\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\]")
                in_window, current = False, None
                for ln in lines:
                    m = stamp.match(ln)
                    if m:
                        current = _dt.strptime(m.group(1), "%Y-%m-%d %H:%M:%S")
                    if current is not None:
                        in_window = start - _td(seconds=5) <= current <= end
                    if in_window:
                        segment.append(ln)
            except (ValueError, TypeError):
                pass
            if not segment:
                segment = lines[-60:]

    # known failure patterns -> targeted hints (generic; site-specific ones
    # come from settings.extra_hints so internal tool names stay out of code)
    text = "\n".join(segment)
    hints: list[str] = []
    for pat, hint in [
        (r"ExpiredToken|AccessDenied|InvalidClientTokenId|credentials",
         "AWS credentials issue - refresh the profile used by this job"),
        (r"ModuleNotFoundError|ImportError", "Python dependency missing in the job's environment"),
        (r"command not found|No such file",
         "Missing binary or wrong path (scheduler PATH differs from your shell)"),
        (r"AUTH_ERROR|429|rate.?limit", "Rate limited - the job should back off and retry"),
        (r"BrokenPipeError|MCP error|Connection closed",
         "An MCP server failed to start or dropped - check its auth/registry"),
        (r"timed out|TimeoutExpired", "A step inside the run timed out"),
        (r"Traceback", "Python exception - the traceback below has the root cause"),
        *[(p, h) for p, h in settings.extra_hints],
    ]:
        if _re.search(pat, text, _re.IGNORECASE):
            hints.append(hint)

    # exit-code based hints come first (log text may not mention the cause)
    if exit_code == 124:
        hints.insert(0, f'TIMEOUT: the run hit its timeout and was killed after '
                        f'{run.get("duration_sec")}s - raise timeout_sec or investigate the hang')
    elif exit_code == 137:
        hints.insert(0, 'SIGKILL (137): likely out of memory or force-killed')
    elif exit_code == 127:
        hints.insert(0, 'Command not found (127): PATH in the scheduler differs from your shell')

    err = _re.compile(r"error|fail|exception|traceback|denied|timed.?out|fatal|no such|BLOCKER",
                      _re.IGNORECASE)
    error_lines = [ln.strip()[:300] for ln in segment if err.search(ln)][-20:]
    return {"run": run, "exit_meaning": meaning, "hints": hints,
            "error_lines": error_lines, "segment_tail": segment[-40:], "log": log_name}


@router.get("/api/backlog")
def api_backlog(settings: Annotated[Settings, Depends(get_settings)]):
    """Backlog kanban: reads backlog/*.md frontmatter (v2 parity).

    Execution state comes from the item's own ``state:`` field - written by
    whoever executes it - so an item never moves on disk: its review note,
    its order and a soft delete all keep pointing at the same path. An
    unrecognised value keeps the item on the board rather than hiding it.
    """
    import re as _re
    base = _backlog_dir(settings)
    out = {"active": [], "running": [], "failed": [], "done": [], "review_notes": []}
    for bucket, d in (("active", base), ("done", base / "done"),
                      ("review_notes", base / "review-notes")):
        if not d.exists():
            continue
        for f in sorted(d.glob("*.md")):
            text = f.read_text(encoding="utf-8", errors="replace")  # read-only: keeps the mtime
            fm = _re.match(r"^---\s*\n(.*?)\n---", text, _re.DOTALL)
            meta = {}
            if fm:
                for ln in fm.group(1).splitlines():
                    if ":" in ln:
                        k, v = ln.split(":", 1)
                        meta[k.strip()] = v.strip()
            title_m = _re.search(r"^#\s+(.+)$", text, _re.MULTILINE)
            item = {
                "file": f.name,
                "title": title_m.group(1) if title_m else f.stem,
                "autonomy": meta.get("autonomy", ""),
                "agent": meta.get("agent", ""),
                "priority": meta.get("priority", ""),
                "created": meta.get("created", ""),
                "order": meta.get("order", ""),
                "state": meta.get("state", ""),
            }
            if bucket == "review_notes":
                item["decision_pending"] = _note_decision_pending(text, meta)
            # only items still on the board carry an execution state
            target = bucket
            if bucket == "active" and item["state"] in ("running", "failed"):
                target = item["state"]
            out[target].append(item)

    def _order_key(item: dict) -> tuple:
        try:
            return (0, int(item["order"]), item["file"])
        except (ValueError, TypeError):
            return (1, 0, item["file"])

    out["active"].sort(key=_order_key)
    out["review_notes"] = _split_review_notes(out)
    return out


# ``## Decisão pendente`` with an optional suffix (": CI", " (dono)"), never "pendentes".
_DECISION_HEADING = re.compile(r"^##[ \t]+Decis[aã]o[ \t]+pendente(?!\w).*$",
                               re.MULTILINE | re.IGNORECASE)
_NO_DECISION = frozenset({"no", "false", "none", "0", "-"})
_CLOSED_HEADING = re.compile(r"^###[ \t]+(.*)$", re.MULTILINE)
_CLOSED_WORD = re.compile(r"\bfechad[oa]\b", re.IGNORECASE)
# "### Ainda não fechado" is the opposite of a close: only a positive heading counts.
_NEGATION = re.compile(r"\b(?:n[aã]o|not|never|nunca|sem)\b", re.IGNORECASE)
_FENCE_OPEN = re.compile(r"^ {0,3}(`{3,}|~{3,})")


def _strip_fenced_code(text: str) -> str:
    """The note without fenced code blocks: a heading quoted in a code sample is
    an example, not a marker. An unclosed fence runs to the end, as in Markdown."""
    out: list[str] = []
    fence: str | None = None
    for line in text.splitlines():
        if fence is None:
            m = _FENCE_OPEN.match(line)
            if m:
                fence = m.group(1)
                continue
            out.append(line)
        elif re.match(rf"^ {{0,3}}{re.escape(fence[0])}{{{len(fence)},}}[ \t]*$", line):
            fence = None
    return "\n".join(out)


def _is_close(heading: str) -> bool:
    return bool(_CLOSED_WORD.search(heading)) and not _NEGATION.search(heading)


def _note_decision_pending(text: str, meta: dict) -> bool:
    """Does this review note still wait on a human decision?

    Only EXPLICIT markers count, never prose: a regex over "decisão do Bruno" gave
    17 hits for 1 real case (measured 31/10/2026). Two markers:
    frontmatter ``decision-pending: <who>`` (e.g. ``bruno``; ``no``/``false``/``none``
    or an empty value mean no decision), or a ``## Decisão pendente`` heading
    (optional suffix allowed) with no positive ``### ... fechado`` heading after the
    last one. Fenced code is ignored, and ``### ... não fechado`` does not close.
    """
    who = meta.get("decision-pending", "").strip().lower()
    if who and who not in _NO_DECISION:
        return True
    body = _strip_fenced_code(unicodedata.normalize("NFC", text))
    heads = list(_DECISION_HEADING.finditer(body))
    if not heads:
        return False
    after = heads[-1].end()
    return not any(_is_close(m.group(1)) for m in _CLOSED_HEADING.finditer(body, after))


def _split_review_notes(out: dict) -> dict:
    """Classify each top-level review note by the item it documents (same stem).

    ``open`` = the item is still in backlog/ (any execution state), ``closed`` = it
    is in backlog/done/, ``orphan`` = neither. ``visible`` is what still waits on
    someone (open, orphan, or any note with a pending decision); ``archived`` is
    the history of closed items. A read filter only: nothing is moved or rewritten.
    """
    open_stems = {i["file"][:-3] for k in BACKLOG_STATES for i in out[k]}
    done_stems = {i["file"][:-3] for i in out["done"]}
    visible: list[dict] = []
    archived: list[dict] = []
    counts = {"open": 0, "closed": 0, "orphan": 0, "decision_pending": 0}
    for note in out["review_notes"]:
        stem = note["file"][:-3]
        status = ("open" if stem in open_stems
                  else "closed" if stem in done_stems else "orphan")
        note["status"] = status
        counts[status] += 1
        counts["decision_pending"] += note["decision_pending"]
        (archived if status == "closed" and not note["decision_pending"]
         else visible).append(note)
    counts.update(visible=len(visible), archived=len(archived),
                  total=len(visible) + len(archived))
    return {"visible": visible, "archived": archived, "counts": counts}


BACKLOG_STATES = ("active", "running", "failed")


class StateBody(BaseModel):
    """Standalone rather than inheriting BacklogFileBody: the shared body models
    are declared further down the module, and an endpoint must not depend on
    where its neighbours happen to sit."""

    file: str
    state: str


@router.post("/api/backlog/state")
def backlog_state(body: StateBody,
                  settings: Annotated[Settings, Depends(get_settings)]):
    """Move a backlog item between board / running / failed.

    ``active`` CLEARS the field instead of writing ``state: active``: a value
    that means "no value" is a second way to say the same thing, and the two
    drift. Whoever executes an item is expected to call this - the dashboard
    only reflects it.
    """
    value = body.state.strip().lower()
    if value not in BACKLOG_STATES:
        raise HTTPException(422, f"invalid state (use {'/'.join(BACKLOG_STATES)})")
    path = _backlog_dir(settings) / _safe_md(body.file)
    if not path.is_file():
        raise HTTPException(404, "backlog item not found")
    if value == "active":
        _clear_frontmatter_field(path, "state")
    else:
        _set_frontmatter_field(path, "state", value)
    return {"ok": True, "state": value}


@router.post("/api/supervisor/job/{job_id}/toggle")
def toggle_job(job_id: str, store: Store):
    """Enable/disable a scheduled job (writes the schedule state path, v2 parity)."""
    sched = store.load_schedule()
    job = next((j for j in sched.get("jobs", []) if j["id"] == job_id), None)
    if not job:
        raise HTTPException(404, "job not found")
    sched = store.schedule_for_edit()
    job = next(j for j in sched.get("jobs", []) if j["id"] == job_id)
    job["enabled"] = not job.get("enabled", True)
    store.save_schedule(sched)
    return {"ok": True, "enabled": job["enabled"], **_schedule_edit_report(store)}


class CronBody(BaseModel):
    cron: str


@router.post("/api/supervisor/job/{job_id}/cron")
def edit_cron(job_id: str, body: CronBody, store: Store):
    """Inline cron editing (v2 parity). Validates 5-field cron shape."""
    import re as _re
    cron = body.cron.strip()
    if not _re.fullmatch(r"[\d*,/\-]+(\s+[\d*,/\-]+){4}", cron):
        raise HTTPException(422, "invalid cron expression (expected 5 fields)")
    sched = store.load_schedule()
    job = next((j for j in sched.get("jobs", []) if j["id"] == job_id), None)
    if not job:
        raise HTTPException(404, "job not found")
    sched = store.schedule_for_edit()
    job = next(j for j in sched.get("jobs", []) if j["id"] == job_id)
    job["cron"] = cron
    store.save_schedule(sched)
    return {"ok": True, "cron": cron, **_schedule_edit_report(store)}


def _schedule_edit_report(store: Datastore) -> dict:
    """What a schedule edit actually changed - never claim the runner moved when it did not."""
    sync = store.schedule_sync()
    return {"saved_to": sync["state"], "applies_to_runner": sync["edits_reach_runner"],
            "warning": sync["warning"]}


# ── Backlog actions (v2 parity: decide on review notes from the UI) ─


class BacklogFileBody(BaseModel):
    file: str


class AutonomyBody(BacklogFileBody):
    autonomy: str


class DiscussBody(BacklogFileBody):
    feedback: str


class RejectBody(BacklogFileBody):
    reason: str = ""


class DeleteBody(BacklogFileBody):
    bucket: str = "active"


def _backlog_dir(settings: Settings) -> Path:
    """Backlog lives in <state_root>/backlog (agents-state/backlog since 01/10/2026, out of
    the tree the kiro-cli v3 engine scans as agents). Only legacy mode falls back to
    agents/backlog (tests and rollback): with an explicit state_dir, agents_dir is read-only."""
    new = settings.state_root / "backlog"
    return new if settings.state_explicit or new.is_dir() else settings.agents_dir / "backlog"


def _safe_md(file: str) -> str:
    """Reject path traversal; backlog files are bare *.md names."""
    from pathlib import Path as _P
    if file != _P(file).name or not file.endswith(".md"):
        raise HTTPException(400, "invalid filename")
    return file


def _set_frontmatter_field(path, field: str, value: str) -> None:
    """Set (replace or append) one frontmatter field, creating the block if absent.

    The closing delimiter is matched WITHOUT swallowing what follows it: a
    greedy ``\\s*`` there eats the blank line before the body, so every edit
    silently reformatted a file the user owns.
    """
    import re as _re
    text = path.read_text(encoding="utf-8", errors="replace")
    fm = _re.match(r"^---[ \t]*\n(.*?)\n---[ \t]*\n", text, _re.DOTALL)
    if fm:
        body = fm.group(1)
        if _re.search(rf"^{field}:\s*.*$", body, _re.MULTILINE):
            new_body = _re.sub(rf"^{field}:\s*.*$", f"{field}: {value}", body,
                               count=1, flags=_re.MULTILINE)
        else:
            new_body = body.rstrip() + f"\n{field}: {value}"
        text = text.replace(fm.group(0), f"---\n{new_body}\n---\n", 1)
    else:
        text = f"---\n{field}: {value}\n---\n\n" + text
    path.write_text(text, encoding="utf-8")


def _clear_frontmatter_field(path, field: str) -> None:
    """Remove one frontmatter field, leaving everything else byte-identical."""
    import re as _re
    text = path.read_text(encoding="utf-8", errors="replace")
    fm = _re.match(r"^---[ \t]*\n(.*?)\n---[ \t]*\n", text, _re.DOTALL)
    if not fm:
        return
    body = _re.sub(rf"^{field}:\s*.*$\n?", "", fm.group(1), flags=_re.MULTILINE)
    path.write_text(text.replace(fm.group(0), f"---\n{body.rstrip()}\n---\n", 1), encoding="utf-8")


def _set_note_feedback(path, label: str, message: str) -> None:
    """Replace or append the '## Human feedback' section of a review note."""
    import re as _re
    text = path.read_text(encoding="utf-8", errors="replace")
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M")
    block = f"## Human feedback\n\n> {label} {stamp}:\n\n{message}\n"
    if _re.search(r"^## Human feedback\b", text, _re.MULTILINE):
        text = _re.sub(r"^## Human feedback\n.*?(?=^## |\Z)", block + "\n",
                       text, count=1, flags=_re.DOTALL | _re.MULTILINE)
    else:
        text = text.rstrip() + "\n\n" + block
    path.write_text(text, encoding="utf-8")


@router.post("/api/backlog/autonomy")
def backlog_autonomy(body: AutonomyBody,
                     settings: Annotated[Settings, Depends(get_settings)]):
    """Change a backlog item's autonomy via its frontmatter (auto/review/blocked)."""
    value = body.autonomy.strip().lower()
    if value not in ("auto", "review", "blocked"):
        raise HTTPException(422, "invalid autonomy (use auto/review/blocked)")
    path = _backlog_dir(settings) / _safe_md(body.file)
    if not path.is_file():
        raise HTTPException(404, "backlog item not found")
    _set_frontmatter_field(path, "autonomy", value)
    return {"ok": True, "autonomy": value}


@router.post("/api/backlog/review-note/approve")
def review_note_approve(body: BacklogFileBody,
                        settings: Annotated[Settings, Depends(get_settings)]):
    """Approve: flip the BACKLOG ITEM's autonomy to auto. Next meta-agent run applies."""
    path = _backlog_dir(settings) / _safe_md(body.file)
    if not path.is_file():
        raise HTTPException(404, "backlog item not found")
    _set_frontmatter_field(path, "autonomy", "auto")
    return {"ok": True, "message": "approved - will apply on next meta-agent run"}


@router.post("/api/backlog/review-note/discuss")
def review_note_discuss(body: DiscussBody,
                        settings: Annotated[Settings, Depends(get_settings)]):
    """Send feedback: note status -> discussing + Human feedback section."""
    if not body.feedback.strip():
        raise HTTPException(422, "feedback is required")
    path = _backlog_dir(settings) / "review-notes" / _safe_md(body.file)
    if not path.is_file():
        raise HTTPException(404, "review note not found")
    _set_frontmatter_field(path, "status", "discussing")
    _set_note_feedback(path, "Added", body.feedback.strip())
    return {"ok": True, "message": "feedback saved - will regenerate on next meta-agent run"}


@router.post("/api/backlog/review-note/reject")
def review_note_reject(body: RejectBody,
                       settings: Annotated[Settings, Depends(get_settings)]):
    """Reject: note status -> rejected. The agent will NOT regenerate it."""
    path = _backlog_dir(settings) / "review-notes" / _safe_md(body.file)
    if not path.is_file():
        raise HTTPException(404, "review note not found")
    _set_frontmatter_field(path, "status", "rejected")
    if body.reason.strip():
        _set_note_feedback(path, "Rejected", body.reason.strip())
    return {"ok": True, "message": "rejected - agent will not regenerate"}


@router.post("/api/backlog/delete")
def backlog_delete(body: DeleteBody,
                   settings: Annotated[Settings, Depends(get_settings)]):
    """Move a discarded item to the centralized user-owned ToDelete folder."""
    file = _safe_md(body.file)
    base = _backlog_dir(settings)
    src = (base / "done" / file) if body.bucket == "done" else (base / file)
    if not src.is_file():
        raise HTTPException(404, "backlog item not found")
    ts = datetime.now().strftime("%Y%m%dT%H%M%S")
    stem = file[:-3]
    trash = Path(os.environ.get(
        "DASHBOARD_TODELETE_DIR", str(Path.home() / "Downloads" / "ToDelete")
    )) / "backlog-deleted"
    trash.mkdir(parents=True, exist_ok=True)
    src.rename(trash / f"{stem}-{ts}.md")
    note_base = base / "review-notes"
    note = (note_base / "applied" / file) if body.bucket == "done" else (note_base / file)
    note_moved = False
    if note.is_file():
        note.rename(trash / f"{stem}-{ts}.review-note.md")
        note_moved = True
    return {"ok": True, "note_moved": note_moved,
            "destination": "Downloads/ToDelete/backlog-deleted"}


class ReorderBody(BaseModel):
    files: list[str]


@router.post("/api/backlog/reorder")
def backlog_reorder(body: ReorderBody,
                    settings: Annotated[Settings, Depends(get_settings)]):
    """Persist the kanban order: write `order: <index>` into each item's frontmatter.

    Missing files are skipped silently (the board may be stale); the response
    says how many were actually updated.
    """
    if not body.files:
        raise HTTPException(422, "files is required")
    base = _backlog_dir(settings)
    safe = [_safe_md(f) for f in body.files]  # reject traversal BEFORE any write
    updated = 0
    for idx, fname in enumerate(safe):
        path = base / fname
        if not path.is_file():
            continue
        _set_frontmatter_field(path, "order", str(idx))
        updated += 1
    return {"ok": True, "updated": updated}


class CreateItemBody(BaseModel):
    """A human proposing work. `autonomy` is not a parameter on purpose: a
    proposal enters the board as `review`, and only a human clicking Approve
    turns it into `auto`. Letting the creator choose would remove the review
    step for exactly the items that most need one."""

    title: str
    body: str = ""
    priority: str = "medium"
    agent: str = ""


@router.post("/api/backlog/create")
def backlog_create(payload: dict = Body(...),  # noqa: B008 - explicit reject below
                   settings: Annotated[Settings, Depends(get_settings)] = None):
    """Create a backlog item from the board - the human side of the loop.

    The board already lets you decide on work an agent proposed; this is how you
    propose your own, without leaving the UI to write a file by hand.
    """
    import re as _re
    if "autonomy" in payload:
        raise HTTPException(
            422, "autonomy is not settable on create: a proposal starts as "
                 "'review' and becomes 'auto' only when a human approves it")
    data = CreateItemBody(**{k: v for k, v in payload.items()
                             if k in CreateItemBody.model_fields})
    title = data.title.strip()
    if not title:
        raise HTTPException(422, "title is required")
    priority = data.priority.strip().lower() or "medium"
    if priority not in ("high", "medium", "low"):
        raise HTTPException(422, "invalid priority (use high/medium/low)")

    # slug: the title is free text, so keep only what is safe as a filename and
    # let _safe_md() be the final gate - the same one every other endpoint uses
    slug = _re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:60] or "item"
    base = _backlog_dir(settings)
    base.mkdir(parents=True, exist_ok=True)
    name, n = f"{slug}.md", 2
    while (base / name).exists():          # never overwrite someone's item
        name, n = f"{slug}-{n}.md", n + 1
    path = base / _safe_md(name)

    fm = ["autonomy: review", f"priority: {priority}",
          f"created: {datetime.now().strftime('%Y-%m-%d')}"]
    if data.agent.strip():
        fm.insert(1, f"agent: {data.agent.strip()}")
    body = data.body.strip()
    path.write_text("---\n" + "\n".join(fm) + f"\n---\n\n# {title}\n"
                    + (f"\n{body}\n" if body else ""), encoding="utf-8")
    return {"ok": True, "file": path.name, "autonomy": "review"}


@router.get("/api/backlog/item")
def backlog_item(bucket: str, file: str,
                 settings: Annotated[Settings, Depends(get_settings)]):
    """Full markdown content of a backlog/review-note item."""
    dirs = {"active": "", "done": "done", "review_notes": "review-notes"}
    if bucket not in dirs or "/" in file or ".." in file or not file.endswith(".md"):
        raise HTTPException(400, "invalid bucket or file")
    path = _backlog_dir(settings) / dirs[bucket] / file
    if not path.is_file():
        raise HTTPException(404, "item not found")
    text = path.read_text(encoding="utf-8", errors="replace")
    # strip frontmatter for the body (meta is already in the list payload)
    import re as _re
    body = _re.sub(r"^---\s*\n.*?\n---\s*\n", "", text, count=1, flags=_re.DOTALL)
    return {"file": file, "bucket": bucket, "content": body}
