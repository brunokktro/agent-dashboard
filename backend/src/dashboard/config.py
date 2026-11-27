"""Configuration for the dashboard.

Every environment-specific value lives here, overridable via env vars
(prefix ``DASHBOARD_``) or a ``.env`` file. No hardcoded usernames,
absolute paths, or service names anywhere else in the codebase.
"""

from __future__ import annotations

import re
from functools import lru_cache
from pathlib import Path

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="DASHBOARD_", env_file=".env", extra="ignore")

    # Root of the agent ecosystem this dashboard observes. Treated as READ-ONLY
    # input when ``state_dir`` is set: specs, configs and runner scripts.
    agents_dir: Path = Path.home() / ".kiro" / "agents"

    # Writable root for every artifact the dashboard mutates (runs.db and its
    # side files, logs, acks, locks, queue, pipe jobs, backlog, the schedule
    # copy). Unset = the legacy ``agents_dir.parent / "agents-state"`` sibling,
    # shared with the ecosystem as before. Env: DASHBOARD_STATE_DIR. Under an app
    # host it defaults to the app's own data dir (see build_settings); it is
    # never read from the host config file, which the app UI can edit.
    state_dir: Path | None = None

    # The operator's declaration that the external scheduler reads the
    # dashboard's schedule COPY (``state_root/schedule.json``). Without it, an
    # explicit state_dir means a toggle or cron edit changes the copy only and
    # the API says so instead of claiming the runner changed.
    schedule_runner_reads_state: bool = False

    host: str = "127.0.0.1"
    port: int = 7780

    # Service name of the scheduler process (used for status lookup via launchctl/systemctl).
    supervisor_service: str = ""

    # Job-id -> agent-name overrides for jobs whose id does not follow "<agent>-<suffix>".
    job_agent_overrides: dict[str, str] = {}

    # Agent name -> human description of its dependencies (shown on detail page).
    agent_deps: dict[str, str] = {}

    # Glob patterns of agent names to HIDE from every view (e.g. vendor-installed
    # agents you do not operate). Env format is JSON: '["vendor-*","kiroom-*"]'.
    exclude_agents: list[str] = []

    # Glob patterns of the ONLY agent names to show. Empty means "show all".
    # Useful when the agents dir is shared with other tools: an allowlist beats
    # chasing a growing exclude list. Exclusions still win over inclusions.
    include_agents: list[str] = []

    # Upstream repo for the on-demand update check ("owner/name"). Set it to
    # your fork to check against your own releases; empty disables the check.
    upstream_repo: str = "brunokktro/agent-dashboard"

    # Site-specific failure hints for the run diagnosis: [regex, hint] pairs
    # matched against the failing run's log segment. Keeps internal tool names
    # out of the code. Env format: '[["corp-sso","SSO expired - reauth"]]'.
    extra_hints: list[list[str]] = []

    # Paths this dashboard no longer serves, mapped to where they now live:
    # {"/old-page": "http://localhost:7781/old-page"}. A page that moved must
    # forward instead of becoming a not-found - a bookmark should never dead-end.
    # Site-specific destinations stay in config, out of the code.
    redirects: dict[str, str] = {}

    # ``host:port`` pairs allowed to call the guarded write endpoints (Host and
    # Origin must both match - see guard.py). Empty means localhost and
    # 127.0.0.1 on ``port``. Set it when a proxy serves the UI under another name.
    write_hosts: list[str] = []

    @field_validator("state_dir", mode="after")
    @classmethod
    def _expand_state_dir(cls, v: Path | None) -> Path | None:
        return v.expanduser() if v is not None else None

    # Alert thresholds
    big_log_mb: int = 50
    stuck_after_minutes: int = 30

    # ── Derived paths ────────────────────────────────────────────────
    # Writable artifacts derive from state_root; agents_dir only feeds reads.
    @property
    def state_explicit(self) -> bool:
        return self.state_dir is not None

    @property
    def state_root(self) -> Path:
        if self.state_dir is not None:
            return self.state_dir
        return self.agents_dir.parent / "agents-state"

    @property
    def db_path(self) -> Path:
        return self.state_root / "runs.db"

    @property
    def log_dir(self) -> Path:
        return self.state_root / "logs"

    @property
    def schedule_source_path(self) -> Path:
        """The ecosystem's schedule. Read-only once state_dir is explicit."""
        return self.agents_dir / "scripts" / "schedule.json"

    @property
    def schedule_state_path(self) -> Path:
        """Where schedule edits land. Legacy mode edits the source in place."""
        if self.state_explicit:
            return self.state_root / "schedule.json"
        return self.schedule_source_path

    @property
    def schedule_path(self) -> Path:
        """The schedule to READ: the state copy once it exists, else the source."""
        state = self.schedule_state_path
        return state if state.exists() else self.schedule_source_path

    @property
    def lock_dir(self) -> Path:
        return self.state_root / "locks"

    @property
    def queue_dir(self) -> Path:
        return self.state_root / "queue"

    @property
    def pipe_jobs_dir(self) -> Path:
        return self.state_root / "pipe-jobs"

    @property
    def legacy_pipe_jobs_dir(self) -> Path:
        """Pre-3.4 location, read for job history only, never written."""
        return self.agents_dir / "pipe-jobs"

    @property
    def scripts_dir(self) -> Path:
        return self.agents_dir / "scripts"


@lru_cache
def get_settings() -> Settings:
    return build_settings()


# Settings keys an app-host config file may override (user-facing knobs only -
# paths and service wiring stay env/manifest-owned).
_HOST_CONFIG_KEYS = ("exclude_agents", "include_agents", "extra_hints",
                     "big_log_mb", "stuck_after_minutes", "job_agent_overrides",
                     "agent_deps", "upstream_repo", "redirects", "write_hosts",
                     "schedule_runner_reads_state")

# The host config may pick the state root only from this fixed set - never a
# path. "app-data" (default) is the app's own data dir; "ecosystem" is the
# legacy agents-state sibling shared with the ecosystem's runners.
STATE_LOCATIONS = ("app-data", "ecosystem")

# The KiroCrew app-name shape (app.json ``name``).
APP_NAME_RE = re.compile(r"[a-z0-9][a-z0-9-]*")


def build_settings() -> Settings:
    """Env-driven Settings, optionally overridden by an app-host config file.

    Under an app host like KiroCrew the backend is spawned with a minimal
    environment - DASHBOARD_* vars cannot reach it. The host persists per-app
    settings at ``$KIROCREW_HOME/apps/$KIROCREW_APP_NAME/data/config.json``
    (editable via its ``PUT /api/apps/{name}/config``), so recognized keys
    from that file win over the (empty) env. Absent or malformed files fall
    back to plain env behavior; unknown keys are ignored.
    """
    import json
    import os

    settings = Settings()
    home, app = os.environ.get("KIROCREW_HOME"), os.environ.get("KIROCREW_APP_NAME")
    # The name becomes a path segment: only the manifest's own shape is accepted, so
    # "..", a slash or any other spelling can never point the state root elsewhere.
    if home and app and APP_NAME_RE.fullmatch(app):
        app_data = Path(home) / "apps" / app / "data"
        try:
            data = json.loads((app_data / "config.json").read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            data = {}
        if not isinstance(data, dict):
            data = {}
        overrides = {k: v for k, v in data.items() if k in _HOST_CONFIG_KEYS}
        # An env DASHBOARD_STATE_DIR (operator-owned) wins. Otherwise the app
        # writes into its own data dir, so a read-only agents_dir mount works
        # with zero config. "ecosystem" restores the shared legacy root.
        if settings.state_dir is None and data.get("state_location") != "ecosystem":
            overrides["state_dir"] = app_data
        if overrides:
            settings = Settings(**{**settings.model_dump(), **overrides})
    return settings
