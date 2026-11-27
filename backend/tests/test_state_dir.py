"""Issue #6: every write lands under the writable state root; agents_dir is only read.

The observed root AND its parent are chmod'ed read-only, but the owner can bypass that on macOS
(and root can everywhere), so permissions are not the proof. Two independent checks are:

* a spy on every filesystem write primitive the backend uses, failing on any target under the
  observed tree and recording the targets under the state root;
* a content/mode/listing snapshot of the observed tree (agents_dir plus its parent, which also
  holds the legacy ``agents-state`` sibling) taken before and re-read after the exercise.
"""

from __future__ import annotations

import builtins
import hashlib
import json
import os
import shutil
import sqlite3
import stat
import sys
import time
from pathlib import Path

import pytest

from dashboard.config import Settings, build_settings, get_settings
from dashboard.main import create_app

from .conftest import NOW, direct_client, make_run

_WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_TRUNC


def _snapshot(root: Path) -> dict[str, tuple]:
    out: dict[str, tuple] = {}
    for p in sorted(root.rglob("*")) + [root]:
        st = p.lstat()
        digest = hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else "dir"
        out[str(p.relative_to(root))] = (stat.S_IMODE(st.st_mode), st.st_size, digest)
    return out


class WriteSpy:
    """Records write targets; raises on any target under ``forbidden``."""

    def __init__(self, forbidden: Path):
        self.forbidden = forbidden.resolve()
        self.targets: list[Path] = []
        self.violations: list[str] = []

    def hit(self, op: str, target) -> None:
        if isinstance(target, int):
            return
        path = Path(os.fsdecode(target)).expanduser()
        path = path if path.is_absolute() else Path.cwd() / path
        path = path.parent.resolve() / path.name
        self.targets.append(path)
        if path == self.forbidden or path.is_relative_to(self.forbidden):
            self.violations.append(f"{op} {path}")
            raise PermissionError(f"write under observed tree: {op} {path}")

    def install(self, mp: pytest.MonkeyPatch) -> None:
        spy = self

        def wrap_path(name, mode_arg=None):
            orig = getattr(Path, name)

            def inner(self, *a, **kw):
                if mode_arg is None:
                    spy.hit(f"Path.{name}", self)
                else:
                    mode = a[0] if a else kw.get("mode", "r")
                    if isinstance(mode, str) and set(mode) & set("wax+"):
                        spy.hit(f"Path.{name}({mode})", self)
                return orig(self, *a, **kw)
            mp.setattr(Path, name, inner)

        for name in ("write_text", "write_bytes", "mkdir", "touch", "unlink", "rmdir"):
            wrap_path(name)
        wrap_path("open", mode_arg=True)
        for name in ("rename", "replace"):
            orig_mv = getattr(Path, name)

            def mv(self, target, _orig=orig_mv, _name=name):
                spy.hit(f"Path.{_name}(src)", self)
                spy.hit(f"Path.{_name}(dst)", target)
                return _orig(self, target)
            mp.setattr(Path, name, mv)

        real_open = builtins.open

        def b_open(file, mode="r", *a, **kw):
            if isinstance(mode, str) and set(mode) & set("wax+"):
                spy.hit(f"open({mode})", file)
            return real_open(file, mode, *a, **kw)
        mp.setattr(builtins, "open", b_open)

        real_os_open = os.open

        def o_open(path, flags, *a, **kw):
            if flags & _WRITE_FLAGS:
                spy.hit("os.open", path)
            return real_os_open(path, flags, *a, **kw)
        mp.setattr(os, "open", o_open)

        for name in ("replace", "rename"):
            orig_os = getattr(os, name)

            def os_mv(src, dst, *a, _orig=orig_os, _name=name, **kw):
                spy.hit(f"os.{_name}(src)", src)
                spy.hit(f"os.{_name}(dst)", dst)
                return _orig(src, dst, *a, **kw)
            mp.setattr(os, name, os_mv)

        real_copy = shutil.copyfile

        def copy(src, dst, *a, **kw):
            spy.hit("shutil.copyfile", dst)
            return real_copy(src, dst, *a, **kw)
        mp.setattr(shutil, "copyfile", copy)

        real_connect = sqlite3.connect

        def connect(database, *a, **kw):
            spy.hit("sqlite3.connect", database)  # SQLite creates -wal/-journal next to it
            return real_connect(database, *a, **kw)
        mp.setattr(sqlite3, "connect", connect)


def _observed_tree(tmp_path: Path) -> tuple[Path, Path]:
    """obs/agents (specs, scripts, schedule source) + obs/agents-state (legacy state)."""
    obs = tmp_path / "obs"
    agents, legacy = obs / "agents", obs / "agents-state"
    (agents / "scripts").mkdir(parents=True)
    (agents / "backlog").mkdir()
    (agents / "pipe-jobs").mkdir()
    (agents / "alpha-agent.md").write_text(
        "---\nname: alpha-agent\ndescription: First test agent\n---\n# Alpha\n", encoding="utf-8")
    (agents / "alpha-agent.json").write_text(json.dumps({"name": "alpha-agent"}), encoding="utf-8")
    (agents / "scripts" / "schedule.json").write_text(json.dumps({"version": 1, "jobs": [
        {"id": "alpha-agent-morning", "script": "alpha.sh", "cron": "0 8 * * 1-5",
         "timeout_sec": 600, "enabled": True}]}), encoding="utf-8")
    runner = agents / "scripts" / "run-agent.sh"
    runner.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    runner.chmod(0o755)
    (agents / "backlog" / "legacy-item.md").write_text("---\nagent: x\n---\n# Legacy\n",
                                                       encoding="utf-8")
    (agents / "pipe-jobs" / "oldjob123456.json").write_text(json.dumps(
        {"status": "running", "prompt": "p", "steps": [
            {"agent": "alpha-agent", "status": "running", "output": ""}]}), encoding="utf-8")
    for st in ("pending", "running", "done", "failed"):
        (legacy / "queue" / st).mkdir(parents=True)
    (legacy / "logs").mkdir()
    conn = sqlite3.connect(legacy / "runs.db")
    conn.execute("CREATE TABLE runs (id INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT, "
                 "started_at TEXT, duration_sec INTEGER, status TEXT, exit_code INTEGER, "
                 "log_path TEXT)")
    make_run(conn, "alpha-agent-morning", "failed", hours_ago=1, exit_code=1)
    conn.commit()
    conn.close()
    return obs, agents


def _seed_state(state: Path) -> None:
    """A failed run to ack and a failed queue item to retry, in the WRITABLE root."""
    state.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(state / "runs.db")
    conn.execute("CREATE TABLE runs (id INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT, "
                 "started_at TEXT, duration_sec INTEGER, status TEXT, exit_code INTEGER, "
                 "log_path TEXT)")
    make_run(conn, "alpha-agent-morning", "failed", hours_ago=1, exit_code=1)
    conn.commit()
    conn.close()
    (state / "queue" / "failed").mkdir(parents=True)
    (state / "queue" / "failed" / "item-failed.json").write_text(json.dumps(
        {"id": "item-failed", "agent": "alpha-agent", "input": "x",
         "created": NOW.isoformat(), "status": "failed", "result": "boom"}), encoding="utf-8")
    (state / "queue" / "pending").mkdir(parents=True)
    (state / "queue" / "pending" / "a2a-1.json").write_text(json.dumps(
        {"id": "a2a-1", "agent": "w", "status": "pending",
         "params": {"source": "a2a-handoff", "handoff_id": "a2a-1"}}), encoding="utf-8")
    (state / "backlog").mkdir()
    (state / "backlog" / "item.md").write_text("---\nagent: x\n---\n# Item\n", encoding="utf-8")


@pytest.fixture()
def app_host(tmp_path, monkeypatch):
    """KiroCrew app host with no config at all: the default must keep agents_dir untouched."""
    obs, agents = _observed_tree(tmp_path)
    home = tmp_path / "crew"
    state = home / "apps" / "agent-dashboard" / "data"
    _seed_state(state)
    monkeypatch.setenv("KIROCREW_HOME", str(home))
    monkeypatch.setenv("KIROCREW_APP_NAME", "agent-dashboard")
    monkeypatch.setenv("DASHBOARD_AGENTS_DIR", str(agents))
    monkeypatch.delenv("DASHBOARD_STATE_DIR", raising=False)
    monkeypatch.delenv("KIROCREW_PROXY_SECRET", raising=False)
    bindir = tmp_path / "bin"
    bindir.mkdir()
    fake = bindir / "kiro-cli"
    fake.write_text("#!/bin/sh\ncat >/dev/null\necho step-ok\n", encoding="utf-8")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}:{os.environ['PATH']}")
    settings = build_settings()
    assert settings.state_dir == state
    yield settings, obs, agents, state
    for d in (obs, agents):  # let tmp_path cleanup succeed
        d.chmod(0o755)


@pytest.mark.skipif(sys.platform == "win32", reason=(
    "POSIX fixtures: the exercise clicks Run on run-agent.sh and pipes through a /bin/sh "
    "kiro-cli, neither runnable on Win32; the write-root contract itself is OS-independent"))
def test_every_write_lands_under_state_dir(app_host, monkeypatch):
    settings, obs, agents, state = app_host
    app = create_app()
    app.dependency_overrides[get_settings] = lambda: settings
    with direct_client(app) as client:  # keeps the loop alive for the pipe task
        _exercise(client, obs, agents, state, monkeypatch)


def _exercise(client, obs, agents, state, monkeypatch):
    before = _snapshot(obs)
    agents.chmod(0o555)
    obs.chmod(0o555)
    spy = WriteSpy(obs)
    spy.install(monkeypatch)

    r = client.get("/api/overview")
    assert r.status_code == 200, r.text
    alert = next(a for a in r.json()["alerts"] if a["type"] == "fail")
    assert alert["ids"]
    assert r.json()["capabilities"]["schedule_edits_reach_runner"] is False

    assert client.post("/api/alerts/ack", json={"ids": alert["ids"].split(",")}).json()["ok"]
    assert client.post("/api/queue/enqueue",
                       json={"agent": "alpha-agent", "input": "hello"}).json()["ok"]
    assert client.post("/api/queue/retry/item-failed").json()["ok"]
    r = client.post("/api/queue/cancel/a2a-1")
    assert r.status_code == 503, "A2A cancel needs the ecosystem lifecycle and its audit"
    assert client.post("/api/trigger-agent/alpha-agent").json()["ok"]

    r = client.post("/api/supervisor/job/alpha-agent-morning/toggle").json()
    assert r["enabled"] is False
    assert r["applies_to_runner"] is False and "do NOT change what runs" in r["warning"]
    assert Path(r["saved_to"]) == state / "schedule.json"
    r = client.post("/api/supervisor/job/alpha-agent-morning/cron", json={"cron": "5 9 * * *"})
    assert r.json()["cron"] == "5 9 * * *"

    assert client.post("/api/backlog/state", json={"file": "item.md",
                                                   "state": "running"}).json()["ok"]
    assert client.post("/api/backlog/state", json={"file": "legacy-item.md",
                                                   "state": "running"}).status_code == 404

    job_id = client.post("/api/pipe/start", json={"prompt": "hi",
                                                  "agents": ["alpha-agent"]}).json()["id"]
    deadline = time.time() + 10
    while client.get(f"/api/pipe/{job_id}").json()["status"] == "running":
        assert time.time() < deadline, "pipe job did not finish"
        time.sleep(0.1)
    assert client.get(f"/api/pipe/{job_id}").json()["steps"][0]["output"] == "step-ok"
    assert client.get("/api/pipe/oldjob123456").json()["status"] == "lost"  # legacy read

    # reads now use the state copy, and the overview says the runner did not follow
    sup = client.get("/api/supervisor").json()
    assert sup["schedule"][0]["enabled"] is False and sup["schedule"][0]["cron"] == "5 9 * * *"
    assert sup["schedule_sync"]["diverged"] is True
    assert any(a["type"] == "warn" and "schedule.json" in a["message"]
               for a in client.get("/api/overview").json()["alerts"])

    assert spy.violations == []
    agents.chmod(0o755)
    obs.chmod(0o755)
    assert _snapshot(obs) == before, "the observed tree changed"
    under_state = {p for p in spy.targets if p.is_relative_to(state.resolve())}
    names = {p.name for p in under_state} | {p.parent.name for p in under_state}
    for expected in ("runs.db", "ack-alerts.json", "schedule.json", "pending",
                     f"{job_id}.json", "oldjob123456.json", "item.md"):
        assert expected in names, f"no write reached the state root for {expected}"
    assert any(p.name.startswith("adhoc-alpha-agent-") for p in under_state)
    assert (state / "pipe-jobs" / "oldjob123456.json").is_file()


def test_schedule_copy_is_initialized_atomically_before_the_write(tmp_path, monkeypatch):
    _, agents = _observed_tree(tmp_path)
    state = tmp_path / "state"
    s = Settings(agents_dir=agents, state_dir=state)
    assert s.schedule_path == s.schedule_source_path  # no copy yet: read the source
    order: list[str] = []
    from dashboard.datastore import Datastore
    store = Datastore(s)
    real_copy, real_save = shutil.copyfile, Datastore.save_schedule
    monkeypatch.setattr(shutil, "copyfile",
                        lambda a, b: (order.append("copy"), real_copy(a, b))[1])
    monkeypatch.setattr(Datastore, "save_schedule",
                        lambda self, d: (order.append("save"), real_save(self, d))[1])
    sched = store.schedule_for_edit()
    sched["jobs"][0]["enabled"] = False
    store.save_schedule(sched)
    assert order == ["copy", "save"]
    assert s.schedule_path == state / "schedule.json"
    source = json.loads(s.schedule_source_path.read_text(encoding="utf-8"))
    assert source["jobs"][0]["enabled"] is True
    assert not list(state.glob(".schedule.json.*")), "temp file left behind"
    store.schedule_for_edit()
    assert order == ["copy", "save"], "an existing copy must never be re-seeded"


def test_legacy_default_and_explicit_runner_declaration(tmp_path, monkeypatch):
    monkeypatch.delenv("KIROCREW_HOME", raising=False)
    monkeypatch.delenv("DASHBOARD_STATE_DIR", raising=False)
    agents = tmp_path / "kiro" / "agents"
    s = Settings(agents_dir=agents)
    assert s.state_explicit is False
    assert s.db_path == tmp_path / "kiro" / "agents-state" / "runs.db"
    assert s.pipe_jobs_dir == tmp_path / "kiro" / "agents-state" / "pipe-jobs"
    assert s.schedule_state_path == agents / "scripts" / "schedule.json"  # edits in place

    monkeypatch.setenv("DASHBOARD_STATE_DIR", "~/somewhere")
    s = build_settings()
    assert s.state_dir == Path.home() / "somewhere"
    s = Settings(agents_dir=agents, state_dir=tmp_path / "st", schedule_runner_reads_state=True)
    from dashboard.datastore import Datastore
    sync = Datastore(s).schedule_sync()
    assert sync["edits_reach_runner"] is True and sync["warning"] is None


def test_host_config_picks_location_never_a_path(tmp_path, monkeypatch):
    home = tmp_path / "crew"
    data = home / "apps" / "agent-dashboard" / "data"
    data.mkdir(parents=True)
    monkeypatch.setenv("KIROCREW_HOME", str(home))
    monkeypatch.setenv("KIROCREW_APP_NAME", "agent-dashboard")
    monkeypatch.setenv("DASHBOARD_AGENTS_DIR", str(tmp_path / "agents"))
    monkeypatch.delenv("DASHBOARD_STATE_DIR", raising=False)

    (data / "config.json").write_text(json.dumps({"state_dir": "/etc"}), encoding="utf-8")
    assert build_settings().state_dir == data, "a path from the app UI must be ignored"

    (data / "config.json").write_text(json.dumps({"state_location": "ecosystem"}), encoding="utf-8")
    s = build_settings()
    assert s.state_dir is None and s.db_path == tmp_path / "agents-state" / "runs.db"

    monkeypatch.setenv("DASHBOARD_STATE_DIR", str(tmp_path / "operator"))
    assert build_settings().state_dir == tmp_path / "operator", "operator env wins"

    monkeypatch.setenv("KIROCREW_APP_NAME", "../escape")
    monkeypatch.delenv("DASHBOARD_STATE_DIR")
    assert build_settings().state_dir is None


@pytest.mark.parametrize("name", ["..", ".", "../escape", "a/b", "agent-dashboard/..",
                                  "Agent-Dashboard", "AGENT", "-lead", "agent_dashboard",
                                  "agent dashboard", "agent-dashboard\n", "a\\b", ""])
def test_app_name_outside_the_manifest_shape_never_picks_the_state_root(tmp_path, monkeypatch,
                                                                       name):
    home = tmp_path / "crew"
    (home / "apps").mkdir(parents=True)
    for d in (home / "apps" / "agent-dashboard" / "data", home / "Agent-Dashboard" / "data"):
        d.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("KIROCREW_HOME", str(home))
    monkeypatch.setenv("KIROCREW_APP_NAME", name)
    monkeypatch.setenv("DASHBOARD_AGENTS_DIR", str(tmp_path / "agents"))
    monkeypatch.delenv("DASHBOARD_STATE_DIR", raising=False)
    assert build_settings().state_dir is None


@pytest.mark.parametrize("name", ["agent-dashboard", "a", "0app", "my-app-2"])
def test_app_name_in_the_manifest_shape_picks_its_data_dir(tmp_path, monkeypatch, name):
    home = tmp_path / "crew"
    monkeypatch.setenv("KIROCREW_HOME", str(home))
    monkeypatch.setenv("KIROCREW_APP_NAME", name)
    monkeypatch.setenv("DASHBOARD_AGENTS_DIR", str(tmp_path / "agents"))
    monkeypatch.delenv("DASHBOARD_STATE_DIR", raising=False)
    assert build_settings().state_dir == home / "apps" / name / "data"


def test_concurrent_schedule_saves_never_corrupt_or_leak_temp_files(tmp_path, monkeypatch):
    """Many threads of ONE process save at once: every result is one complete write."""
    import threading

    from dashboard import datastore
    from dashboard.datastore import Datastore

    _, agents = _observed_tree(tmp_path)
    state = tmp_path / "state"
    s = Settings(agents_dir=agents, state_dir=state)
    store = Datastore(s)
    names: list[str] = []
    unlocked: list[str] = []
    real = Path.replace

    def spy(self, target):
        names.append(self.name)
        if not datastore._SCHEDULE_LOCK._is_owned():   # Windows: replace races fail
            unlocked.append(self.name)
        return real(self, target)

    monkeypatch.setattr(Path, "replace", spy)
    big = "x" * 20_000           # large enough that interleaved writes would show
    errors: list[BaseException] = []

    def save(i: int) -> None:
        try:
            barrier.wait()
            for _ in range(10):
                store.save_schedule({"version": 1, "writer": i, "pad": big, "jobs": []})
        except BaseException as e:   # noqa: BLE001 - surfaced below
            errors.append(e)

    done = threading.Event()
    reads: list[dict] = []

    def read() -> None:   # readers hold the file open, which also blocks a Windows replace
        try:
            barrier.wait()
            while not done.is_set():
                if s.schedule_state_path.exists():
                    reads.append(store.load_schedule())
        except BaseException as e:   # noqa: BLE001 - surfaced below
            errors.append(e)

    barrier = threading.Barrier(18)
    threads = [threading.Thread(target=save, args=(i,)) for i in range(16)]
    readers = [threading.Thread(target=read) for _ in range(2)]
    for t in threads + readers:
        t.start()
    for t in threads:
        t.join()
    done.set()
    for t in readers:
        t.join()
    assert errors == []
    assert unlocked == [], "every replace must hold the schedule lock"
    assert all(r["pad"] == big for r in reads)            # every read is one complete write
    final = json.loads((state / "schedule.json").read_text(encoding="utf-8"))
    assert final["pad"] == big and final["writer"] in range(16)
    assert len(names) == 160 and len(set(names)) == 160, "temp names must be unique per write"
    assert not list(state.glob(".schedule.json.*")), "temp file left behind"
