"""Run-button contract: a run started here is recorded where this dashboard reads,
the observed agents dir is never written, and no child ever holds the gateway
credential.

Everything runs for real: the API spawns the scaffolded Python runners, they run
``bin/record-run.py``, which runs a fixture ``kiro-cli`` (or a job script) that
dumps its own environment. Then the run is read back through the dashboard API.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from dashboard import api, proxy_auth, streams
from dashboard.api import _children, reap_children
from dashboard.config import Settings, get_settings
from dashboard.main import create_app

from .conftest import BASE_URL, REPO_ROOT, install_python_runners, pid_running
from .test_request_gate import PROXY_BASE, SECRET, _signed

POSIX_ONLY = pytest.mark.skipif(os.name == "nt", reason="POSIX permissions and pty")

_DUMP = '''\
import json, os, sys
from pathlib import Path
Path(os.environ["ENV_CAPTURE"]).write_text(json.dumps(
    {"env": dict(os.environ), "argv": sys.argv[1:]}))
print("fixture output")
'''

ALIAS = "SOME_TOOL_CONFIG"          # an innocent name carrying the secret's value
PROOF = "KIROCREW_GATEWAY_ORIGIN_PROOF"
HOST_TOKEN = "KIROCREW_APP_TOKEN"
HEADER_ENV = "HTTP_X_KIROCREW_PRINCIPAL"


def _fake_cli(bin_dir: Path) -> None:
    bin_dir.mkdir(parents=True, exist_ok=True)
    body = bin_dir / "dump_env.py"
    body.write_text(_DUMP, encoding="utf-8")
    if os.name == "nt":
        (bin_dir / "kiro-cli.cmd").write_text(f'@"{sys.executable}" "{body}" %*\r\n',
                                              encoding="utf-8")
    else:
        launcher = bin_dir / "kiro-cli"
        launcher.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{body}" "$@"\n',
                            encoding="utf-8")
        launcher.chmod(launcher.stat().st_mode | stat.S_IEXEC)


def _tree(root: Path) -> dict[str, str]:
    """Every file under ``root`` with its content hash: the observed dir's fingerprint."""
    out = {}
    for p in sorted(root.rglob("*")):
        if p.is_file():
            out[str(p.relative_to(root))] = hashlib.sha256(p.read_bytes()).hexdigest()
    return out


def _wait_reaped(before: set) -> None:
    new = set(_children) - before
    deadline = time.time() + 60
    while (set(_children) & new) and time.time() < deadline:
        reap_children()
        time.sleep(0.05)
    assert not (set(_children) & new), "runner never finished"


def _set_readonly(root: Path, readonly: bool) -> None:
    for p in [root, *root.rglob("*")]:
        mode = p.stat().st_mode
        if readonly:
            p.chmod(mode & ~(stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH))
        else:
            p.chmod(mode | stat.S_IWUSR)


@pytest.fixture()
def runner_env(ecosystem, tmp_path, monkeypatch):
    scripts = ecosystem.agents_dir / "scripts"
    install_python_runners(scripts)
    for f in ("run-agent.sh", "run-scheduled.sh"):   # the Python family on POSIX too
        (scripts / f).unlink(missing_ok=True)
    (scripts / "beta.py").write_text(_DUMP, encoding="utf-8")
    sched = json.loads((scripts / "schedule.json").read_text(encoding="utf-8"))
    for job in sched["jobs"]:
        if job["id"] == "beta-agent":
            job["script"] = "beta.py"
    (scripts / "schedule.json").write_text(json.dumps(sched), encoding="utf-8")
    _fake_cli(tmp_path / "fakebin")
    monkeypatch.setenv("PATH", f"{tmp_path / 'fakebin'}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("DASHBOARD_DIR", str(REPO_ROOT))
    # Stale values a parent shell might carry: the API must override both.
    monkeypatch.setenv("DASHBOARD_AGENTS_DIR", str(tmp_path / "elsewhere"))
    monkeypatch.setenv("DASHBOARD_STATE_DIR", str(tmp_path / "elsewhere-state"))
    return tmp_path


def _rows(client: TestClient, agent: str) -> list[dict]:
    r = client.get(f"/api/agent/{agent}")
    assert r.status_code == 200, r.text
    return r.json()["runs"]


@pytest.mark.parametrize("explicit", [False, True], ids=["legacy-sibling", "explicit-state"])
def test_run_buttons_record_where_the_dashboard_reads(ecosystem, runner_env, tmp_path,
                                                      monkeypatch, explicit):
    settings = (Settings(agents_dir=ecosystem.agents_dir, state_dir=tmp_path / "private-state",
                         supervisor_service="") if explicit else ecosystem)
    app = create_app()
    app.dependency_overrides[get_settings] = lambda: settings
    client = TestClient(app, base_url=BASE_URL, headers={"origin": BASE_URL})
    observed = _tree(ecosystem.agents_dir)
    if explicit and os.name != "nt":
        _set_readonly(ecosystem.agents_dir, True)   # a read-only mount, for real
    try:
        before_agent = len(_rows(client, "alpha-agent"))
        before_job = len(_rows(client, "beta-agent"))
        for path in ("/api/trigger-agent/alpha-agent", "/api/trigger/beta-agent"):
            monkeypatch.setenv("ENV_CAPTURE", str(tmp_path / f"{path.rsplit('/', 1)[1]}.json"))
            before = set(_children)
            r = client.post(path)
            assert r.status_code == 200, r.text
            _wait_reaped(before)
        # visible through the dashboard's own API, i.e. in the runs.db it reads
        assert len(_rows(client, "alpha-agent")) == before_agent + 1
        assert len(_rows(client, "beta-agent")) == before_job + 1
        assert (settings.state_root / "runs.db").exists()
        # the runner was told where to read and where to record
        seen = json.loads((tmp_path / "beta-agent.json").read_text(encoding="utf-8"))["env"]
        assert seen["DASHBOARD_AGENTS_DIR"] == str(settings.agents_dir)
        assert seen["DASHBOARD_STATE_DIR"] == str(settings.state_root)
        assert seen["AGENTS_DIR"] == str(settings.state_root)
    finally:
        if explicit and os.name != "nt":
            _set_readonly(ecosystem.agents_dir, False)
    assert _tree(ecosystem.agents_dir) == observed, "the observed agents dir was written"
    assert not (ecosystem.agents_dir / "runs.db").exists()


def test_mutation_without_state_env_the_run_lands_where_nobody_reads(ecosystem, runner_env,
                                                                    tmp_path, monkeypatch):
    """Negative control: the pre-3.4 runner env (agents dir as AGENTS_DIR) records into
    the observed dir, invisible to the dashboard. Proves the test above can fail."""
    monkeypatch.setattr(api, "_runner_env",
                        lambda settings, **extra: proxy_auth.child_env(
                            {**os.environ, "AGENTS_DIR": str(settings.agents_dir),
                             "DASHBOARD_AGENTS_DIR": str(settings.agents_dir)}, **extra))
    monkeypatch.delenv("DASHBOARD_STATE_DIR")
    runners = ecosystem.agents_dir / "scripts"
    for f in ("run-agent.py",):   # the old runner: records into AGENTS_DIR=agents dir
        text = (runners / f).read_text(encoding="utf-8")
        text = text.replace("state_dir(agents_dir)", "agents_dir")
        (runners / f).write_text(text, encoding="utf-8")
    app = create_app()
    app.dependency_overrides[get_settings] = lambda: ecosystem
    client = TestClient(app, base_url=BASE_URL, headers={"origin": BASE_URL})
    before_rows = len(_rows(client, "alpha-agent"))
    monkeypatch.setenv("ENV_CAPTURE", str(tmp_path / "a.json"))
    before = set(_children)
    assert client.post("/api/trigger-agent/alpha-agent").status_code == 200
    _wait_reaped(before)
    assert len(_rows(client, "alpha-agent")) == before_rows
    assert (ecosystem.agents_dir / "runs.db").exists()


# ── N1: no child ever holds the gateway credential ──────────────────────────
@pytest.fixture()
def managed(monkeypatch):
    monkeypatch.setenv("KIROCREW_PROXY_SECRET", SECRET)
    monkeypatch.setenv(PROOF, "proof-derived-from-the-secret")
    monkeypatch.setenv(HOST_TOKEN, "host-minted-token")
    monkeypatch.setenv(HEADER_ENV, "forwarded-principal")
    monkeypatch.setenv(ALIAS, SECRET)
    monkeypatch.setenv("WRAPPED_GATEWAY_VALUE", f"Bearer {SECRET}")
    monkeypatch.setenv("KIROCREW_APP_NAME", "agent-dashboard")   # harmless, kept


def _assert_clean(env: dict[str, str]) -> None:
    for name in ("KIROCREW_PROXY_SECRET", PROOF, HOST_TOKEN, HEADER_ENV, ALIAS,
                 "WRAPPED_GATEWAY_VALUE"):
        assert name not in env, name
    assert SECRET not in json.dumps(env)


def test_child_env_strips_every_gateway_credential(managed):
    env = proxy_auth.child_env()
    _assert_clean(env)
    assert env["KIROCREW_APP_NAME"] == "agent-dashboard"   # control: non-credential kept
    assert "PATH" in env
    # extra cannot smuggle it back in
    _assert_clean(proxy_auth.child_env(KIROCREW_PROXY_SECRET=SECRET, OTHER=SECRET))


def test_run_buttons_never_hand_the_secret_to_an_agent(ecosystem, runner_env, tmp_path,
                                                       monkeypatch, managed):
    app = create_app()
    app.dependency_overrides[get_settings] = lambda: ecosystem
    client = TestClient(app, base_url=PROXY_BASE)
    for path, cap in (("/api/trigger-agent/alpha-agent", "agent.json"),
                      ("/api/trigger/beta-agent", "job.json")):
        monkeypatch.setenv("ENV_CAPTURE", str(tmp_path / cap))
        before = set(_children)
        r = client.post(path, headers=_signed("POST", path, kind="owner-session"))
        assert r.status_code == 200, r.text
        _wait_reaped(before)
        _assert_clean(json.loads((tmp_path / cap).read_text(encoding="utf-8"))["env"])


def test_mutation_raw_environ_would_hand_the_secret_over(ecosystem, runner_env, tmp_path,
                                                         monkeypatch, managed):
    """Negative control: without child_env the fixture agent does receive the secret."""
    monkeypatch.setattr(proxy_auth, "child_env",
                        lambda base=None, **extra: {**(base or os.environ), **extra})
    app = create_app()
    app.dependency_overrides[get_settings] = lambda: ecosystem
    client = TestClient(app, base_url=PROXY_BASE)
    monkeypatch.setenv("ENV_CAPTURE", str(tmp_path / "leak.json"))
    before = set(_children)
    path = "/api/trigger-agent/alpha-agent"
    assert client.post(path, headers=_signed("POST", path, kind="owner-session")).status_code == 200
    _wait_reaped(before)
    leaked = json.loads((tmp_path / "leak.json").read_text(encoding="utf-8"))["env"]
    assert leaked["KIROCREW_PROXY_SECRET"] == SECRET


class _CapturedExec:
    """Stands in for ``asyncio.create_subprocess_exec``: records argv and env, then
    behaves like a kiro-cli that reads its prompt and exits 0 with no output."""

    def __init__(self) -> None:
        self.calls: list[tuple[tuple, dict]] = []

    async def __call__(self, *argv, **kwargs):
        import asyncio

        self.calls.append((argv, kwargs.get("env")))
        stdout = asyncio.StreamReader()
        stdout.feed_eof()

        class _Stdin:
            def write(self, _data):
                pass

            async def drain(self):
                pass

            def close(self):
                pass

        class _Proc:
            returncode = 0
            stdin, pid = _Stdin(), 0

            async def wait(self):
                return 0

            def kill(self):
                pass

        proc = _Proc()
        proc.stdout = stdout
        return proc


def _run_no_pty_chain(ecosystem, monkeypatch, job_id: str) -> _CapturedExec:
    """Drive the pipe's no-pty branch, the one native Windows runs, on any OS."""
    import asyncio

    from dashboard import pipe

    fake = _CapturedExec()
    monkeypatch.setattr(pipe, "_HAS_PTY", False)
    monkeypatch.setattr(pipe.asyncio, "create_subprocess_exec", fake)
    monkeypatch.setitem(pipe._jobs, job_id, {
        "status": "running", "prompt": "hi",
        "steps": [{"agent": "alpha-agent", "status": "pending", "output": "",
                   "cli_name": "alpha-agent"}]})
    asyncio.run(asyncio.wait_for(pipe._run_chain(ecosystem, job_id), timeout=10))
    assert pipe._jobs[job_id]["status"] == "done", pipe._jobs[job_id]
    return fake


def test_no_pty_pipe_step_never_hands_the_secret_to_kiro_cli(ecosystem, monkeypatch, managed):
    """The Windows-equivalent of the pipe integration test below: the env handed to
    ``create_subprocess_exec`` for kiro-cli is the scrubbed one."""
    fake = _run_no_pty_chain(ecosystem, monkeypatch, "no-pty-scrub")
    (argv, env), = fake.calls
    assert argv[:3] == ("kiro-cli", "chat", "--agent")
    assert env is not None and "PATH" in env               # control: a real env was passed
    _assert_clean(env)


def test_mutation_no_pty_pipe_with_raw_environ_would_leak(ecosystem, monkeypatch, managed):
    """Negative control: without child_env the same captured env carries the secret."""
    monkeypatch.setattr(proxy_auth, "child_env",
                        lambda base=None, **extra: {**(base or os.environ), **extra})
    (_, env), = _run_no_pty_chain(ecosystem, monkeypatch, "no-pty-leak").calls
    assert env["KIROCREW_PROXY_SECRET"] == SECRET


@pytest.mark.skipif(sys.platform == "win32", reason=(
    "integration pipe run needs a fixture kiro-cli that asyncio can spawn; on Win32 "
    "create_subprocess_exec resolves only kiro-cli.exe, not a .cmd shim. The Windows "
    "branch's env scrub is covered by test_no_pty_pipe_step_never_hands_the_secret_to_kiro_cli"))
def test_pipe_chain_never_hands_the_secret_to_an_agent(ecosystem, runner_env, tmp_path,
                                                       monkeypatch, managed):
    monkeypatch.setenv("ENV_CAPTURE", str(tmp_path / "pipe.json"))
    app = create_app()
    app.dependency_overrides[get_settings] = lambda: ecosystem
    with TestClient(app, base_url=PROXY_BASE) as client:
        start = "/api/pipe/start"
        body = json.dumps({"prompt": "hi", "agents": ["alpha-agent"]}).encode()
        r = client.post(start, content=body,
                        headers={"content-type": "application/json",
                                 **_signed("POST", start, body, kind="owner-session")})
        assert r.status_code == 200, r.text
        status = f"/api/pipe/{r.json()['id']}"
        deadline = time.time() + 30
        while time.time() < deadline:
            if client.get(status, headers=_signed("GET", status)).json()["status"] != "running":
                break
            time.sleep(0.1)
    _assert_clean(json.loads((tmp_path / "pipe.json").read_text(encoding="utf-8"))["env"])


@POSIX_ONLY
def test_terminal_shell_never_holds_the_secret(tmp_path, monkeypatch, managed):
    cap = tmp_path / "shell.json"
    shell = tmp_path / "fake-shell"
    dump = tmp_path / "dump.py"
    dump.write_text("import json, os\n"
                    f"open({str(cap)!r}, 'w').write(json.dumps(dict(os.environ)))\n",
                    encoding="utf-8")
    shell.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{dump}"\n', encoding="utf-8")
    shell.chmod(0o755)
    monkeypatch.setenv("SHELL", str(shell))
    monkeypatch.setattr(streams, "_sessions", {})
    sess = streams._spawn("secret-probe")
    try:
        deadline = time.time() + 10
        while not cap.exists() and time.time() < deadline:
            time.sleep(0.05)
        _assert_clean(json.loads(cap.read_text(encoding="utf-8")))
    finally:
        streams._kill("secret-probe")
    assert sess.pid > 0


# ── N3: a timeout kills the whole tree ──────────────────────────────────────
GRANDCHILD = '''\
import os, subprocess, sys, time
child = subprocess.Popen([sys.executable, "-c",
    "import subprocess, sys, time\\n"
    "g = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])\\n"
    "open(sys.argv[1], 'w').write(str(g.pid))\\n"
    "time.sleep(120)\\n", sys.argv[1]])
open(sys.argv[2], "w").write(str(child.pid))
time.sleep(120)
'''


def _pids(tmp_path: Path) -> list[int]:
    deadline = time.time() + 15
    files = (tmp_path / "gc.pid", tmp_path / "c.pid")
    while time.time() < deadline and not all(f.exists() and f.read_text(encoding="utf-8")
                                             for f in files):
        time.sleep(0.05)
    return [int(f.read_text(encoding="utf-8")) for f in files]


def _gone(pids: list[int]) -> bool:
    deadline = time.time() + 10
    while time.time() < deadline and any(pid_running(p) for p in pids):
        time.sleep(0.1)
    return not any(pid_running(p) for p in pids)


def _tree_script(tmp_path: Path) -> Path:
    script = tmp_path / "tree.py"
    script.write_text(GRANDCHILD, encoding="utf-8")
    return script


def test_record_run_timeout_kills_child_and_grandchild(tmp_path):
    script = _tree_script(tmp_path)
    r = subprocess.run([sys.executable, str(REPO_ROOT / "bin" / "record-run.py"),
                        "--timeout", "2", "tree-job", sys.executable, str(script),
                        str(tmp_path / "gc.pid"), str(tmp_path / "c.pid")],
                       env={**os.environ, "AGENTS_DIR": str(tmp_path / "state")}, timeout=60)
    assert r.returncode == 124
    pids = _pids(tmp_path)
    assert _gone(pids), f"descendants still alive: {[p for p in pids if pid_running(p)]}"


def test_run_scheduled_direct_timeout_kills_child_and_grandchild(tmp_path):
    agents = tmp_path / "agents"
    install_python_runners(agents / "scripts")
    wrapper = agents / "scripts" / "tree.py"
    wrapper.write_text(
        "import subprocess, sys\n"
        f"sys.exit(subprocess.call([sys.executable, {str(_tree_script(tmp_path))!r}, "
        f"{str(tmp_path / 'gc.pid')!r}, {str(tmp_path / 'c.pid')!r}]))\n", encoding="utf-8")
    env = {**os.environ, "DASHBOARD_AGENTS_DIR": str(agents),
           "DASHBOARD_DIR": str(tmp_path / "no-dashboard")}   # the direct branch
    r = subprocess.run([sys.executable, str(agents / "scripts" / "run-scheduled.py"),
                        "tree", "tree.py", "2"], env=env, timeout=60)
    assert r.returncode == 124
    pids = _pids(tmp_path)
    assert _gone(pids), f"descendants still alive: {[p for p in pids if pid_running(p)]}"


def test_mutation_plain_subprocess_timeout_orphans_the_grandchild(tmp_path):
    """Negative control: ``subprocess.run(timeout=)`` kills only the direct child."""
    script = _tree_script(tmp_path)
    with pytest.raises(subprocess.TimeoutExpired):
        subprocess.run([sys.executable, str(script), str(tmp_path / "gc.pid"),
                        str(tmp_path / "c.pid")], timeout=2)
    pids = _pids(tmp_path)
    try:
        assert any(pid_running(p) for p in pids)
    finally:
        for p in pids:
            if os.name == "nt":
                subprocess.run(["taskkill", "/T", "/F", "/PID", str(p)], capture_output=True)
            else:
                with contextlib.suppress(ProcessLookupError):
                    os.kill(p, 9)
