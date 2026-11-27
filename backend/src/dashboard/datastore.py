"""Read layer over the agent ecosystem's data sources.

The dashboard is a CONSUMER of these artifacts - the supervisor and the
agent scripts own them. This module reads runs.db (SQLite), the queue
directories, schedule.json, lock files and agent markdown specs. Every write
the dashboard performs lands under ``Settings.state_root`` (see config.py);
``agents_dir`` is only read.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import sqlite3
import tempfile
import threading
from datetime import datetime, timedelta
from fnmatch import fnmatch
from pathlib import Path
from typing import Any

from .config import Settings

QUEUE_STATES = ("pending", "running", "done", "failed")
_FRONTMATTER_RE = re.compile(r"^---\s*\n(.*?)\n---\s*\n", re.DOTALL)
_DESCRIPTION_RE = re.compile(r"description:\s*[\"']?(.+?)[\"']?\s*$", re.MULTILINE)


# Every read, materialization and atomic replace of the schedule in this process
# goes through one lock. Unique temp names keep concurrent writers from sharing
# bytes, but on Windows ``os.replace`` onto a file another thread is replacing or
# reading fails with PermissionError (12 of 160 saves on the CI runner). The
# writes are a few KB, so serializing them costs nothing measurable. Reentrant
# because schedule_for_edit() reads through load_schedule().
_SCHEDULE_LOCK = threading.RLock()


def _unique_temp(target: Path, suffix: str) -> Path:
    """A new, empty temp file next to ``target`` (same filesystem, so the rename is
    atomic), unique per call: ``tempfile.mkstemp`` creates it with O_EXCL."""
    fd, name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=suffix, dir=target.parent)
    os.close(fd)
    return Path(name)


class Datastore:
    def __init__(self, settings: Settings) -> None:
        self.s = settings

    # ── Agents registry ─────────────────────────────────────────────
    def load_agents(self) -> dict[str, dict[str, Any]]:
        """Agents come in two shapes, both first-class:

        - ``.md`` spec with YAML frontmatter carrying a ``name`` field
          (this ecosystem's convention);
        - bare ``.json`` kiro-cli agent config with ``name`` + ``tools``
          (kiro-cli's native format - some installs have ONLY these).

        An ``.md`` + ``.json`` pair is ONE agent, described by the ``.md``.

        The dashboard's identity is the FILENAME stem (runs, logs and queue
        are keyed by it), but kiro-cli resolves ``--agent`` by the ``name``
        field INSIDE the .json config. When they differ, a command composed
        with the stem fails with "no agent with name X found" - so each
        agent also carries ``cli_name``: the config's name when present,
        the stem otherwise.
        """

        def config_name(path: Path) -> str | None:
            try:
                data = json.loads(path.read_text(errors="replace"))
            except (json.JSONDecodeError, OSError):
                return None
            name = data.get("name") if isinstance(data, dict) else None
            return name if isinstance(name, str) and name.strip() else None

        agents: dict[str, dict[str, Any]] = {}
        for md in sorted(self.s.agents_dir.glob("*.md")):
            try:
                text = md.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            fm = _FRONTMATTER_RE.match(text)
            if not fm or not re.search(r"^name:\s*\S", fm.group(1), re.MULTILINE):
                continue
            desc_m = _DESCRIPTION_RE.search(fm.group(1))
            desc = desc_m.group(1).strip().rstrip("\"'") if desc_m else ""
            if desc in {">", "|", ">-", "|-"}:
                # YAML folded/literal block: description is on the following indented lines
                lines = fm.group(1).splitlines()
                idx = next((i for i, ln in enumerate(lines)
                            if ln.lstrip().startswith("description:")), None)
                block: list[str] = []
                if idx is not None:
                    for ln in lines[idx + 1:]:
                        if ln.startswith((" ", "\t")) and ln.strip():
                            block.append(ln.strip())
                        elif ln.strip():
                            break
                desc = " ".join(block)
            cfg_path = self.s.agents_dir / f"{md.stem}.json"
            agents[md.stem] = {
                "name": md.stem,
                "description": desc,
                "has_config": cfg_path.exists(),
                "cli_name": config_name(cfg_path) or md.stem,
            }
        # JSON-only agents: a .json is an agent config (not policy/state noise)
        # when it parses AND carries both "name" and "tools" keys.
        for cfg in sorted(self.s.agents_dir.glob("*.json")):
            if cfg.stem in agents:
                continue  # already described by its .md spec
            try:
                data = json.loads(cfg.read_text(errors="replace"))
            except (json.JSONDecodeError, OSError):
                continue
            if not isinstance(data, dict) or "name" not in data or "tools" not in data:
                continue
            cli = data.get("name")
            agents[cfg.stem] = {
                "name": cfg.stem,
                "description": str(data.get("description", "")).strip(),
                "has_config": True,
                "cli_name": cli if isinstance(cli, str) and cli.strip() else cfg.stem,
            }
        if self.s.include_agents:
            agents = {n: a for n, a in agents.items()
                      if any(fnmatch(n, pat) for pat in self.s.include_agents)}
        if self.s.exclude_agents:
            agents = {n: a for n, a in agents.items()
                      if not any(fnmatch(n, pat) for pat in self.s.exclude_agents)}
        return agents

    def resolve_agent(self, job_id: str) -> str:
        """Map a schedule job id to its agent name."""
        if job_id in self.s.job_agent_overrides:
            return self.s.job_agent_overrides[job_id]
        base = re.sub(r"-(morning|afternoon|evening|daily|weekly)$", "", job_id)
        return self.s.job_agent_overrides.get(base, base)

    # ── runs.db ─────────────────────────────────────────────────────
    @contextlib.contextmanager
    def db(self):
        self.s.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.s.db_path)
        conn.row_factory = sqlite3.Row
        # Run the schema create on EVERY open, idempotently: an empty or
        # truncated db file already exists, so a first_time-only guard would
        # skip the CREATE and leave every read throwing "no such table: runs".
        conn.execute(
            "CREATE TABLE IF NOT EXISTS runs (id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "job_id TEXT, started_at TEXT, duration_sec INTEGER, status TEXT, "
            "exit_code INTEGER, log_path TEXT)")
        conn.commit()
        try:
            yield conn
        finally:
            conn.close()

    def agent_run_stats(self, conn: sqlite3.Connection, name: str) -> dict[str, Any]:
        # A run stamped in the future (clock skew, UTC container, bad seed) must
        # never become the "last run": it renders a negative relative time and
        # diverges from views that order by id. NULL started_at rows are kept.
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        rows = conn.execute(
            "SELECT status, duration_sec, started_at FROM runs "
            "WHERE (job_id = ? OR job_id LIKE ?) "
            "AND (started_at IS NULL OR started_at <= ?) "
            "ORDER BY started_at DESC, id DESC",
            (name, f"{name}-%", now),
        ).fetchall()
        if not rows:
            return {"total": 0, "ok": 0, "fail": 0, "avg_dur": 0, "last": None,
                    "trend": "none", "score": 0, "recent": []}
        total = len(rows)
        ok = sum(1 for r in rows if r["status"] == "success")
        durations = [r["duration_sec"] for r in rows if r["duration_sec"]]
        week_ago = (datetime.now() - timedelta(days=7)).strftime("%Y-%m-%d")
        recent_7 = [r for r in rows if r["started_at"] and r["started_at"] >= week_ago]
        if recent_7:
            score = sum(1 for r in recent_7 if r["status"] == "success") * 100 // len(recent_7)
        else:
            score = ok * 100 // total
        last5 = [r["status"] for r in rows[:5]]
        prev5 = [r["status"] for r in rows[5:10]]
        if not prev5:
            trend = "none"
        else:
            ok_last = sum(1 for s in last5 if s == "success")
            ok_prev = sum(1 for s in prev5 if s == "success")
            trend = "up" if ok_last > ok_prev else ("down" if ok_last < ok_prev else "flat")
        return {
            "total": total, "ok": ok, "fail": total - ok,
            "avg_dur": sum(durations) // len(durations) if durations else 0,
            "last": dict(rows[0]), "trend": trend, "score": score,
            "recent": [dict(r) for r in rows[:10]],
        }

    def runs_for_agent(self, conn: sqlite3.Connection, name: str, limit: int = 20) -> list[dict]:
        rows = conn.execute(
            "SELECT * FROM runs WHERE job_id = ? OR job_id LIKE ? "
            "ORDER BY started_at DESC, id DESC LIMIT ?",
            (name, f"{name}-%", limit),
        ).fetchall()
        return [dict(r) for r in rows]

    def timeline(self, conn: sqlite3.Connection, limit: int = 15) -> list[dict]:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM runs ORDER BY started_at DESC, id DESC LIMIT ?", (limit,)).fetchall()]

    def daily_chart(self, conn: sqlite3.Connection, days: int = 7) -> list[dict]:
        now = datetime.now()
        out = []
        for i in range(days - 1, -1, -1):
            d = now - timedelta(days=i)
            ds = d.strftime("%Y-%m-%d")
            ok = conn.execute(
                "SELECT COUNT(*) FROM runs WHERE date(started_at)=? AND status='success'", (ds,)
            ).fetchone()[0]
            fail = conn.execute(
                "SELECT COUNT(*) FROM runs WHERE date(started_at)=? AND status='failed'", (ds,)
            ).fetchone()[0]
            out.append({"day": d.strftime("%a"), "date": ds, "ok": ok, "fail": fail})
        return out

    # ── Schedule / locks ────────────────────────────────────────────
    def load_schedule(self) -> dict[str, Any]:
        with _SCHEDULE_LOCK:
            if self.s.schedule_path.exists():
                return json.loads(self.s.schedule_path.read_text(encoding="utf-8"))
        return {"jobs": []}

    def schedule_for_edit(self) -> dict[str, Any]:
        """The schedule an edit starts from, with the state copy materialized first.

        With an explicit state_dir the source under agents_dir is never written:
        the first edit copies it atomically into the state root, and from then
        on reads and writes use that copy.
        """
        state, source = self.s.schedule_state_path, self.s.schedule_source_path
        with _SCHEDULE_LOCK:
            if self.s.state_explicit and not state.exists() and source.is_file():
                state.parent.mkdir(parents=True, exist_ok=True)
                tmp = _unique_temp(state, ".init")
                try:
                    shutil.copyfile(source, tmp)
                    tmp.replace(state)
                finally:
                    tmp.unlink(missing_ok=True)
            return self.load_schedule()

    def save_schedule(self, sched: dict[str, Any]) -> None:
        """Atomic replace through a temp file unique to THIS write.

        A pid-based name is shared by every thread of the server, so two
        concurrent saves would write the same temp file and one would rename
        the other's half-written bytes into place. The replace itself runs
        under ``_SCHEDULE_LOCK`` (see there for the Windows failure it stops).
        """
        path = self.s.schedule_state_path
        with _SCHEDULE_LOCK:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = _unique_temp(path, ".tmp")
            try:
                with tmp.open("w", encoding="utf-8") as fh:
                    fh.write(json.dumps(sched, indent=2, ensure_ascii=False))
                    fh.flush()
                    os.fsync(fh.fileno())
                tmp.replace(path)
            finally:
                tmp.unlink(missing_ok=True)

    def schedule_sync(self) -> dict[str, Any]:
        """Whether a schedule edit made here reaches the external scheduler.

        Legacy mode edits the source in place, so it does. With an explicit
        state_dir the edit lands in the state copy; it reaches the runner only
        if the operator pointed the runner at that copy and said so via
        ``schedule_runner_reads_state``. Otherwise the answer is honest: no.
        """
        s = self.s
        follows = (not s.state_explicit) or s.schedule_runner_reads_state
        state, source = s.schedule_state_path, s.schedule_source_path
        out: dict[str, Any] = {
            "source": str(source), "state": str(state),
            "using_state_copy": s.state_explicit and state.exists(),
            "edits_reach_runner": follows, "diverged": False, "warning": None,
        }
        if follows:
            return out
        if out["using_state_copy"] and source.is_file():
            try:
                out["diverged"] = (json.loads(state.read_text())
                                   != json.loads(source.read_text()))
            except (OSError, json.JSONDecodeError):
                out["diverged"] = True
        out["warning"] = (
            f"Schedule edits are saved to {state} only. The scheduler reads {source}, "
            "which this dashboard treats as read-only, so toggles and cron edits do NOT "
            "change what runs. Point the scheduler at the state copy and set "
            "schedule_runner_reads_state=true, or apply the change to the source yourself.")
        return out

    def job_for_agent(self, sched: dict, name: str) -> dict | None:
        jobs = sched.get("jobs", [])
        for j in jobs:
            if j["id"] == name or j["id"].startswith(f"{name}-"):
                return j
        for j in jobs:
            if j.get("script", "").startswith(name):
                return j
        return None

    def active_locks(self) -> list[str]:
        if not self.s.lock_dir.exists():
            return []
        active = []
        for lock in self.s.lock_dir.glob("*.lock"):
            try:
                pid = int(lock.read_text().strip())
                os.kill(pid, 0)
                active.append(lock.stem)
            except (ValueError, ProcessLookupError, PermissionError, OSError):
                pass
        return active

    # ── Queue ───────────────────────────────────────────────────────
    def queue_counts(self) -> dict[str, int]:
        return {st: len(list((self.s.queue_dir / st).glob("*.json")))
                if (self.s.queue_dir / st).exists() else 0
                for st in QUEUE_STATES}

    def load_queue_items(self, done_within_hours: int | None = 24) -> list[dict]:
        items: list[dict] = []
        cutoff = (datetime.now() - timedelta(hours=done_within_hours or 0)).isoformat()
        for state in QUEUE_STATES:
            d = self.s.queue_dir / state
            if not d.exists():
                continue
            for f in d.glob("*.json"):
                try:
                    item = json.loads(f.read_text(errors="replace"))
                except (json.JSONDecodeError, OSError):
                    continue
                item["status"] = state  # directory is the source of truth
                item.setdefault("priority", "medium")
                item["_state"] = state
                if state == "done" and done_within_hours:
                    completed = item.get("completedAt", item.get("created", ""))
                    if completed and completed < cutoff:
                        continue
                items.append(item)
        order = {"running": 0, "pending": 1, "failed": 2, "done": 3}
        items.sort(key=lambda x: (order.get(x["_state"], 9), x.get("created", "")), reverse=False)
        # newest first within each state
        items.sort(key=lambda x: (order.get(x["_state"], 9),))
        grouped: list[dict] = []
        for state in ("running", "pending", "failed", "done"):
            block = [i for i in items if i["_state"] == state]
            block.sort(key=lambda x: x.get("created", ""), reverse=True)
            grouped.extend(block)
        return grouped

    def queue_stuck_items(self) -> list[str]:
        d = self.s.queue_dir / "running"
        if not d.exists():
            return []
        cutoff = (datetime.now() - timedelta(minutes=self.s.stuck_after_minutes)).isoformat()
        stuck = []
        for f in d.glob("*.json"):
            try:
                item = json.loads(f.read_text(errors="replace"))
            except (json.JSONDecodeError, OSError):
                continue
            if item.get("created", "") < cutoff:
                stuck.append(item.get("id", f.stem))
        return stuck

    def queue_item_path(self, state: str, item_id: str) -> Path:
        """Target path for writing an item into a state dir."""
        if state not in QUEUE_STATES:
            raise ValueError(f"invalid queue state: {state}")
        safe = Path(item_id).name  # strip any path components
        return self.s.queue_dir / state / f"{safe}.json"

    def find_queue_item(self, state: str, item_id: str) -> Path | None:
        """Locate an item by id: filename match first, then the id FIELD inside
        each json (real queues have files whose name differs from the id)."""
        direct = self.queue_item_path(state, item_id)
        if direct.exists():
            return direct
        d = self.s.queue_dir / state
        if not d.exists():
            return None
        for f in d.glob("*.json"):
            try:
                if json.loads(f.read_text(errors="replace")).get("id") == item_id:
                    return f
            except (json.JSONDecodeError, OSError):
                continue
        return None

    # ── Alerts / acks ───────────────────────────────────────────────
    @property
    def _ack_path(self) -> Path:
        return self.s.log_dir / "ack-alerts.json"

    def load_acked(self) -> set[str]:
        if self._ack_path.exists():
            try:
                return set(json.loads(self._ack_path.read_text()))
            except (json.JSONDecodeError, OSError):
                pass
        return set()

    def save_acked(self, acked: set[str]) -> None:
        self._ack_path.parent.mkdir(parents=True, exist_ok=True)
        self._ack_path.write_text(json.dumps(sorted(acked)))

    def big_logs(self) -> list[tuple[str, int]]:
        if not self.s.log_dir.exists():
            return []
        limit = self.s.big_log_mb * 1024 * 1024
        return [(f.name, f.stat().st_size // (1024 * 1024))
                for f in self.s.log_dir.glob("*.log") if f.stat().st_size > limit]

    def log_files(self, limit: int = 30) -> list[dict]:
        if not self.s.log_dir.exists():
            return []
        logs = sorted(self.s.log_dir.glob("*.log"), key=lambda p: p.stat().st_mtime, reverse=True)
        return [{"name": p.name, "size_kb": p.stat().st_size // 1024,
                 "mtime": datetime.fromtimestamp(p.stat().st_mtime).isoformat()}
                for p in logs[:limit]]
