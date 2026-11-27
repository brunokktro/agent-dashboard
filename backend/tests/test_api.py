"""API contract tests via TestClient against the temp ecosystem."""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import pytest


def test_overview_shape(client):
    r = client.get("/api/overview")
    assert r.status_code == 200
    body = r.json()
    assert set(body) == {"agents", "metrics", "alerts", "timeline", "schedule",
                         "chart", "capabilities", "schedule_sync"}
    assert body["metrics"]["total_runs"] == 4
    assert len(body["agents"]) == 2
    assert len(body["chart"]) == 7


def test_agent_detail(client):
    r = client.get("/api/agent/alpha-agent")
    assert r.status_code == 200
    body = r.json()
    assert body["info"]["name"] == "alpha-agent"
    assert body["info"]["cli_name"] == "alpha-agent"
    assert body["stats"]["total"] == 2
    assert body["job"]["id"] == "alpha-agent-morning"


def test_api_exposes_cli_name_when_config_name_differs(client, ecosystem):
    """Regression (field report): the terminal button composes
    ``kiro-cli chat --agent <name>``; with a .json config whose internal
    ``name`` differs from the filename, kiro-cli fails with "no agent with
    name X found" unless the API hands the frontend the resolvable name."""
    (ecosystem.agents_dir / "alpha-agent.json").write_text(json.dumps({
        "name": "alpha-cli-name", "description": "cfg", "tools": []}), encoding="utf-8")
    detail = client.get("/api/agent/alpha-agent").json()
    assert detail["info"]["cli_name"] == "alpha-cli-name"
    overview = client.get("/api/overview").json()
    alpha = next(a for a in overview["agents"] if a["name"] == "alpha-agent")
    assert alpha["cli_name"] == "alpha-cli-name"


def test_agent_404(client):
    assert client.get("/api/agent/ghost").status_code == 404


def test_queue_endpoint(client):
    r = client.get("/api/queue")
    body = r.json()
    assert body["counts"]["pending"] == 1
    assert all(not k.startswith("_") for item in body["items"] for k in item)


def test_health_sorted_worst_first(client):
    body = client.get("/api/health").json()
    scores = [a["score"] for a in body["agents"] if a["total"] > 0]
    assert scores == sorted(scores)


def test_logs_endpoint(client):
    assert client.get("/api/logs").json() == {"files": []}


def test_ack_alerts(client):
    r = client.post("/api/alerts/ack", json={"ids": ["10", "11"]})
    assert r.json()["ok"] is True
    # persisted: second call accumulates
    r = client.post("/api/alerts/ack", json={"ids": ["12"]})
    assert r.json()["acked"] == 3


def test_queue_retry_moves_failed_to_pending(client, ecosystem):
    r = client.post("/api/queue/retry/item-failed")
    assert r.json()["ok"] is True
    pending = ecosystem.queue_dir / "pending" / "item-failed.json"
    assert pending.exists()
    item = json.loads(pending.read_text(encoding="utf-8"))
    assert item["status"] == "pending"
    assert "result" not in item
    assert not (ecosystem.queue_dir / "failed" / "item-failed.json").exists()


def test_queue_cancel_moves_pending_to_done(client, ecosystem):
    r = client.post("/api/queue/cancel/item-pending")
    assert r.json()["ok"] is True
    done = ecosystem.queue_dir / "done" / "item-pending.json"
    assert done.exists()
    # audit vocabulary, not "cancelled"
    assert json.loads(done.read_text(encoding="utf-8"))["status"] == "canceled"


def test_enqueue_creates_pending_item(client, ecosystem):
    r = client.post("/api/queue/enqueue",
                    json={"agent": "beta-agent", "input": "test task"})
    body = r.json()
    assert body["ok"] is True
    assert (ecosystem.queue_dir / "pending" / f"{body['id']}.json").exists()


def test_enqueue_validates_empty(client):
    assert client.post("/api/queue/enqueue",
                       json={"agent": " ", "input": ""}).status_code == 422


def test_supervisor_endpoint(client):
    body = client.get("/api/supervisor").json()
    assert body["status"] == "unknown"  # no service configured in tests
    assert body["total_runs"] == 4
    assert len(body["schedule"]) == 2


def test_observability_agent(client):
    body = client.get("/api/observability/agent/alpha-agent").json()
    assert body["agent"] == "alpha-agent"
    keys = {"date", "p50", "p95", "p99", "runs", "success_rate"}
    assert all(keys <= set(s) for s in body["series"])
    for s in body["series"]:
        assert s["p50"] <= s["p95"] <= s["p99"]


def test_observability_heatmap(client):
    body = client.get("/api/observability/heatmap").json()
    assert all(0 <= c["dow"] <= 6 and 0 <= c["hour"] <= 23 for c in body["cells"])
    assert sum(c["runs"] for c in body["cells"]) == 4


def test_queue_retry_when_filename_differs_from_id(client, ecosystem):
    """Regression: real queue files often have filename != item id (HTTP 404 bug)."""
    import json as _json
    f = ecosystem.queue_dir / "failed" / "some-other-filename.json"
    f.write_text(_json.dumps({"id": "mnzx1h6c", "agent": "alpha-agent",
                              "input": "x", "status": "failed", "created": "2026-08-06T00:00:00"}),
                 encoding="utf-8")
    r = client.post("/api/queue/retry/mnzx1h6c")
    assert r.status_code == 200
    assert not f.exists()
    assert (ecosystem.queue_dir / "pending" / "mnzx1h6c.json").exists()


def test_trigger_without_runner_script_is_a_clear_error(client, ecosystem):
    """Regression (field report): fresh clones have no run-agent.sh /
    run-scheduled.sh (they belong to the observed ecosystem, not this repo).
    Triggering must explain that, not crash with an opaque 500."""
    from .conftest import platform_runner

    r = client.post("/api/trigger-agent/alpha-agent")
    assert r.status_code == 503
    assert platform_runner("run-agent") in r.json()["detail"]

    r = client.post("/api/trigger/alpha-agent-morning")
    assert r.status_code == 503
    assert platform_runner("run-scheduled") in r.json()["detail"]


@pytest.mark.skipif(sys.platform == "win32", reason=(
    "POSIX shell-runner contract (run-agent.sh with ${AGENT_CLI_NAME}); Windows never runs .sh - "
    "the same env contract for run-agent.py is test_python_runner_receives_cli_name_via_env"))
def test_trigger_hands_runner_the_cli_name_via_env(client, ecosystem):
    """Regression (field report, same family as the terminal-button bug):
    the Run button passes the FILENAME stem to run-agent.sh - that is the
    dashboard identity and must stay, because record-run keys the run by it.
    But kiro-cli resolves ``--agent`` by the config's internal ``name``, so
    the runner also needs the resolvable name: it travels as the
    AGENT_CLI_NAME env var, and the scaffolded runner uses
    ``${AGENT_CLI_NAME:-$AGENT}`` for the chat command."""
    import stat
    import time

    (ecosystem.agents_dir / "alpha-agent.json").write_text(json.dumps({
        "name": "alpha-cli-name", "description": "cfg", "tools": []}), encoding="utf-8")

    capture = ecosystem.agents_dir / "trigger-capture.txt"
    runner = ecosystem.agents_dir / "scripts" / "run-agent.sh"
    runner.write_text(
        "#!/usr/bin/env bash\n"
        f'echo "arg1=$1 cli=${{AGENT_CLI_NAME:-}}" > "{capture}"\n', encoding="utf-8")
    runner.chmod(runner.stat().st_mode | stat.S_IEXEC)

    r = client.post("/api/trigger-agent/alpha-agent")
    assert r.status_code == 200

    deadline = time.time() + 5
    while not capture.exists() and time.time() < deadline:
        time.sleep(0.05)
    assert capture.exists(), "runner script was never invoked"
    content = capture.read_text(encoding="utf-8").strip()
    # identity arg stays the filename stem; resolvable name rides the env var
    assert content == "arg1=alpha-agent cli=alpha-cli-name", content
    capture.unlink()


def test_diagnose_uses_configured_extra_hints(ecosystem):
    """Site-specific failure patterns (internal auth tools etc.) come from
    DASHBOARD_EXTRA_HINTS config - the public code stays generic."""
    import sqlite3

    from dashboard.config import Settings, get_settings
    from dashboard.main import create_app

    from .conftest import direct_client

    log = ecosystem.log_dir / "alpha-agent-morning.log"
    log.write_text("[2026-08-06 10:00:00] ERROR: corp-sso session expired\n", encoding="utf-8")
    conn = sqlite3.connect(ecosystem.db_path)
    conn.execute(
        "INSERT INTO runs (job_id, started_at, duration_sec, status, exit_code, log_path) "
        "VALUES (?,?,?,?,?,?)",
        ("alpha-agent-morning", "2026-08-06 10:00:00", 5, "failed", 1,
         "logs/alpha-agent-morning.log"))
    run_id = conn.execute("SELECT MAX(id) FROM runs").fetchone()[0]
    conn.commit()
    conn.close()

    s = Settings(agents_dir=ecosystem.agents_dir, supervisor_service="",
                 extra_hints=[["corp-sso", "Corporate SSO expired - re-authenticate"]])
    app = create_app()
    app.dependency_overrides[get_settings] = lambda: s
    r = direct_client(app).get(f"/api/runs/{run_id}/diagnose")
    assert r.status_code == 200
    assert "Corporate SSO expired - re-authenticate" in r.json()["hints"]


def test_health_endpoint(client):
    """Liveness for supervisors (KiroCrew polls backend.healthCheck).
    Reports the effective port so a shell wrapper can locate the UI."""
    r = client.get("/healthz")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "ok"
    assert isinstance(body["port"], int)
    # /api/apphost mirrors it under /api/ - app-shell proxies only forward /api/*
    assert client.get("/api/apphost").json() == body


def test_health_path_belongs_to_the_spa(client):
    """Regression: an API route at /health hijacked the SPA's Health page - a
    reload or a direct visit answered JSON instead of the app. The liveness
    probe lives at /healthz precisely so this path stays the page's."""
    r = client.get("/health")
    assert r.status_code != 200 or "application/json" not in r.headers.get("content-type", ""), (
        "GET /health must not answer JSON - it is the Health page's route")


def test_overview_reports_runner_capabilities(client, ecosystem):
    """The Run buttons delegate to runner scripts owned by the observed
    ecosystem. The UI must know whether they exist so it can disable the
    button instead of offering a click that always 503s."""
    caps = client.get("/api/overview").json()["capabilities"]
    assert caps == {"run_agent": False, "run_job": False, "schedule_edits_reach_runner": True}

    from .conftest import platform_runner
    (ecosystem.agents_dir / "scripts" / platform_runner("run-agent")).write_text("#!/bin/sh\n",
                                                                                 encoding="utf-8")
    caps = client.get("/api/overview").json()["capabilities"]
    assert caps["run_agent"] is True and caps["run_job"] is False


def test_supervisor_reports_runner_capabilities(client, ecosystem):
    caps = client.get("/api/supervisor").json()["capabilities"]
    assert caps["run_job"] is False
    from .conftest import platform_runner
    (ecosystem.agents_dir / "scripts" / platform_runner("run-scheduled")).write_text("#!/bin/sh\n",
                                                                                     encoding="utf-8")
    assert client.get("/api/supervisor").json()["capabilities"]["run_job"] is True


def test_agent_detail_reports_runner_capabilities(client, ecosystem):
    caps = client.get("/api/agent/alpha-agent").json()["capabilities"]
    assert caps["run_agent"] is False
    from .conftest import platform_runner
    (ecosystem.agents_dir / "scripts" / platform_runner("run-agent")).write_text("#!/bin/sh\n",
                                                                                 encoding="utf-8")
    assert client.get("/api/agent/alpha-agent").json()["capabilities"]["run_agent"] is True


def test_include_agents_narrows_to_an_allowlist(ecosystem):
    """A shared agents dir (e.g. ~/.kiro/agents) also holds agents installed by
    other tools. An allowlist is the ergonomic inverse of excluding a growing
    list of vendor prefixes: when set, ONLY matching agents are shown."""
    import json as _json

    from dashboard.config import Settings
    from dashboard.datastore import Datastore

    (ecosystem.agents_dir / "VendorPack-thing.json").write_text(_json.dumps({
        "name": "VendorPack-thing", "description": "installed by another tool", "tools": []}),
        encoding="utf-8")
    s = Settings(agents_dir=ecosystem.agents_dir, include_agents=["alpha-*"])
    agents = Datastore(s).load_agents()
    assert set(agents) == {"alpha-agent"}


def test_exclude_wins_over_include(ecosystem):
    from dashboard.config import Settings
    from dashboard.datastore import Datastore

    s = Settings(agents_dir=ecosystem.agents_dir,
                 include_agents=["*-agent"], exclude_agents=["beta-*"])
    assert set(Datastore(s).load_agents()) == {"alpha-agent"}


def test_version_endpoint_reports_current_without_network(client):
    """The check is on demand only - a plain GET never calls out, so the
    dashboard makes no background network requests."""
    body = client.get("/api/version").json()
    assert body["current"] == __import__("dashboard").__version__
    assert body["latest"] is None and body["update_available"] is False
    assert body["checked"] is False


def test_version_endpoint_check_handles_unreachable_upstream(client, monkeypatch):
    """An upstream that cannot be reached is reported as an error, never as
    'you are up to date' - a failed check is not a verdict."""
    import dashboard.api as api_mod

    def boom(_url, timeout=0):
        raise OSError("no network")

    monkeypatch.setattr(api_mod, "_fetch_upstream_version", boom)
    body = client.get("/api/version?check=1").json()
    assert body["checked"] is True
    assert body["update_available"] is False
    assert "no network" in body["error"]


def test_version_comparison_table():
    """Includes the case that matters for a project living on -alpha.N: two
    pre-releases of the same release must still compare."""
    from dashboard.api import _newer

    newer = [("3.0.0", "3.0.0-alpha.1"), ("3.0.1", "3.0.0"),
             ("3.0.0-alpha.2", "3.0.0-alpha.1"), ("3.0.0-beta.1", "3.0.0-alpha.9"),
             ("3.1.0", "3.0.9"), ("4.0.0-alpha.1", "3.9.9")]
    not_newer = [("3.0.0", "3.0.0"), ("2.9.0", "3.0.0"),
                 ("3.0.0-alpha.1", "3.0.0"), ("3.0.0-alpha.1", "3.0.0-alpha.2"),
                 ("3.0.0-alpha.9", "3.0.0-beta.1")]
    for latest, current in newer:
        assert _newer(latest, current), f"{latest} should be newer than {current}"
    for latest, current in not_newer:
        assert not _newer(latest, current), f"{latest} should NOT be newer than {current}"


def test_version_is_consistent_across_the_repo():
    """The update check compares the upstream app.json against the package's
    __version__, so the two must never drift - nor pyproject's, which is what a
    pip/uv install reports. One test beats three places to remember."""
    import re
    from pathlib import Path

    import dashboard

    root = Path(dashboard.__file__).resolve().parents[3]
    app_json = json.loads((root / "app.json").read_text(encoding="utf-8"))["version"]
    pyproject = re.search(r'^version = "([^"]+)"',
                          (root / "backend/pyproject.toml").read_text(encoding="utf-8"),
                          re.MULTILINE).group(1)
    assert dashboard.__version__ == app_json == pyproject, (
        f"version drift: __init__={dashboard.__version__} "
        f"app.json={app_json} pyproject={pyproject}")


def test_version_endpoint_is_never_cached(client):
    """Regression: without no-store the browser heuristically caches this GET,
    so the second click on the button answers from cache and the check silently
    stops checking."""
    for url in ("/api/version", "/api/version?check=1"):
        r = client.get(url)
        assert r.headers.get("cache-control") == "no-store", url


def test_spa_cache_policy(tmp_path, monkeypatch):
    """Regression: index.html without Cache-Control gets heuristically cached,
    keeps pointing at the previous bundle hash, and the user stays on the old
    app after an update - silently defeating the update check. The shell must
    revalidate; fingerprinted assets may be cached forever."""
    import dashboard.main as main_mod

    from .conftest import direct_client

    dist = tmp_path / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text("<html><div id='root'></div></html>", encoding="utf-8")
    (dist / "assets" / "index-abc123.js").write_text("console.log(1)", encoding="utf-8")
    (dist / "favicon.svg").write_text("<svg/>", encoding="utf-8")
    monkeypatch.setattr(main_mod, "FRONTEND_DIST", dist)
    c = direct_client(main_mod.create_app())

    assert c.get("/").headers["cache-control"] == "no-cache"
    assert c.get("/agents").headers["cache-control"] == "no-cache"   # SPA route
    assert c.get("/favicon.svg").headers["cache-control"] == "no-cache"  # replaced in place
    asset = c.get("/assets/index-abc123.js").headers["cache-control"]
    assert "immutable" in asset and "max-age=31536000" in asset


# ── Failed-run alert: KPI, alert total and Ack ids must agree ───────────
def _add_failures(ecosystem, n: int) -> list[int]:
    import sqlite3

    from .conftest import make_run
    conn = sqlite3.connect(ecosystem.agents_dir.parent / "agents-state" / "runs.db")
    for i in range(n):
        make_run(conn, "beta-agent", "failed", hours_ago=1 + i * 0.1, exit_code=1)
    conn.commit()
    ids = [r[0] for r in conn.execute(
        "SELECT id FROM runs WHERE status='failed' AND job_id='beta-agent' ORDER BY id DESC")]
    conn.close()
    return ids


def _fail_alert(body):
    return next((a for a in body["alerts"] if a["type"] == "fail"), None)


def test_fail_alert_14_failures_shows_latest_10_and_acks_all(client, ecosystem):
    """Regression: KPI said 14 while the alert said 10, because the alert query
    had LIMIT 10 and the message used the length of the truncated list."""
    ids = _add_failures(ecosystem, 14)
    body = client.get("/api/overview").json()
    assert body["metrics"]["fail_24h"] == 14
    alert = _fail_alert(body)
    assert alert["message"] == "14 failed run(s) in last 24h (showing latest 10)"
    assert [f["id"] for f in alert["items"]] == ids[:10]
    assert sorted(alert["ids"].split(","), key=int) == sorted(map(str, ids), key=int)

    # Ack with exactly what the UI sends clears the hidden 4 too
    client.post("/api/alerts/ack", json={"ids": alert["ids"].split(",")})
    body = client.get("/api/overview").json()
    assert _fail_alert(body) is None
    assert body["metrics"]["fail_24h"] == 14  # raw KPI unchanged by ack


def test_fail_alert_10_or_fewer_is_unchanged(client, ecosystem):
    ids = _add_failures(ecosystem, 10)
    alert = _fail_alert(client.get("/api/overview").json())
    assert alert["message"] == "10 failed run(s) in last 24h"
    assert [f["id"] for f in alert["items"]] == ids
    assert alert["ids"] == ",".join(map(str, ids))


def test_fail_alert_partially_acked_counts_only_unacked(client, ecosystem):
    ids = _add_failures(ecosystem, 14)
    # ack the 5 most recent: 9 unacked remain, including older ones that the
    # old LIMIT-then-filter query would have hidden
    client.post("/api/alerts/ack", json={"ids": [str(i) for i in ids[:5]]})
    body = client.get("/api/overview").json()
    assert body["metrics"]["fail_24h"] == 14
    alert = _fail_alert(body)
    assert alert["message"] == "9 failed run(s) in last 24h"
    assert [f["id"] for f in alert["items"]] == ids[5:]
    assert alert["ids"] == ",".join(map(str, ids[5:]))


RUN_SCHEDULED = Path.home() / ".kiro" / "agents" / "scripts" / "run-scheduled.sh"


def test_fail_alert_excludes_exit75_skipped_runs(client, ecosystem):
    """Contract with run-scheduled.sh: exit 75 (EX_TEMPFAIL, transient deferral) is
    recorded as status='skipped' and must stay out of the alert, its Ack ids and the
    KPI. Kills the `status IN ('failed','skipped')` mutant that survived review."""
    import sqlite3

    from .conftest import make_run
    ids = _add_failures(ecosystem, 3)
    conn = sqlite3.connect(ecosystem.agents_dir.parent / "agents-state" / "runs.db")
    for i in range(4):
        make_run(conn, "beta-agent", "skipped", hours_ago=0.5 + i * 0.05, exit_code=75)
    conn.commit()
    skipped = {str(r[0]) for r in conn.execute("SELECT id FROM runs WHERE status='skipped'")}
    conn.close()

    body = client.get("/api/overview").json()
    alert = _fail_alert(body)
    assert alert["message"] == "3 failed run(s) in last 24h"
    assert alert["ids"] == ",".join(map(str, ids))
    assert not skipped & set(alert["ids"].split(","))
    assert body["metrics"]["fail_24h"] == 3


def test_run_scheduled_records_exit75_as_skipped():
    """Producer side of the contract above, read from the real script when present."""
    if not RUN_SCHEDULED.is_file():
        pytest.skip("run-scheduled.sh not installed on this host")
    src = RUN_SCHEDULED.read_text(encoding="utf-8")
    assert re.search(r'EXIT_CODE -eq 75 \]; then\s+STATUS="skipped"', src)
    assert "'$STATUS'" in src.split("INSERT INTO runs", 1)[1]


def test_fail_alert_acked_subset_still_truncates(client, ecosystem):
    ids = _add_failures(ecosystem, 14)
    client.post("/api/alerts/ack", json={"ids": [str(ids[0]), str(ids[1])]})
    alert = _fail_alert(client.get("/api/overview").json())
    assert alert["message"] == "12 failed run(s) in last 24h (showing latest 10)"
    assert [f["id"] for f in alert["items"]] == ids[2:12]
    assert alert["ids"] == ",".join(map(str, ids[2:]))


# --- runner selection by platform (issue #9) --------------------------------
# Simulated through api._WINDOWS, never os.name: rebinding os.name would also
# switch pathlib to WindowsPath on this POSIX host. The real Windows behavior is
# exercised by the Windows CI job (test_child_reaping.py, win32-only tests).
def _scripts(ecosystem, *names):
    for n in names:
        (ecosystem.agents_dir / "scripts" / n).write_text("# fixture\n", encoding="utf-8")
    return ecosystem.agents_dir / "scripts"


def test_windows_selects_python_runner_through_this_interpreter(ecosystem, monkeypatch):
    from dashboard import api
    monkeypatch.setattr(api, "_WINDOWS", True)
    d = _scripts(ecosystem, "run-agent.sh", "run-agent.py", "run-scheduled.py")
    assert api._runner_command(ecosystem, "agent") == [sys.executable, str(d / "run-agent.py")]
    assert api._runner_command(ecosystem, "job") == [sys.executable, str(d / "run-scheduled.py")]


def test_windows_never_selects_a_shell_runner(client, ecosystem, monkeypatch):
    """A .sh is not a Win32 program: with only .sh runners present, Windows
    reports the Run actions unavailable and the 503 names the .py it needs."""
    from dashboard import api
    monkeypatch.setattr(api, "_WINDOWS", True)
    _scripts(ecosystem, "run-agent.sh", "run-scheduled.sh")
    assert api._runner_command(ecosystem, "agent") is None
    caps = client.get("/api/overview").json()["capabilities"]
    assert caps["run_agent"] is False and caps["run_job"] is False
    r = client.post("/api/trigger-agent/alpha-agent")
    assert r.status_code == 503
    detail = r.json()["detail"]
    assert "run-agent.py" in detail and "never executed" in detail
    r = client.post("/api/trigger/alpha-agent-morning")
    assert r.status_code == 503 and "run-scheduled.py" in r.json()["detail"]


def test_posix_keeps_the_shell_runner_when_present(ecosystem, monkeypatch):
    """Existing POSIX ecosystems are unchanged: .sh wins over .py, run directly."""
    from dashboard import api
    monkeypatch.setattr(api, "_WINDOWS", False)
    d = _scripts(ecosystem, "run-agent.sh", "run-agent.py")
    assert api._runner_command(ecosystem, "agent") == [str(d / "run-agent.sh")]


def test_posix_falls_back_to_python_runner(ecosystem, monkeypatch):
    from dashboard import api
    monkeypatch.setattr(api, "_WINDOWS", False)
    d = _scripts(ecosystem, "run-scheduled.py")
    assert api._runner_command(ecosystem, "job") == [sys.executable, str(d / "run-scheduled.py")]
    assert api._runner_command(ecosystem, "agent") is None


def test_posix_missing_runner_names_both_options(client, monkeypatch):
    from dashboard import api
    monkeypatch.setattr(api, "_WINDOWS", False)
    detail = client.post("/api/trigger-agent/alpha-agent").json()["detail"]
    assert "run-agent.sh" in detail and "run-agent.py" in detail
