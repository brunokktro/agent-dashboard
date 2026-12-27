# Agent Dashboard

**Local-first observability for AI agent ecosystems.** Built for [Kiro CLI](https://kiro.dev) agents, adaptable to anything that can record a run - cron jobs, launchd services, Claude Code hooks.

Watch your agents live: what ran, what failed and *why*, what's queued, when everything happens - plus a multi-terminal console to chat with several agents at once and pipe them into each other.

![Overview](docs/img/overview.png)

## Why - your AI agents need infrastructure too

Running AI agents locally sounds simple - until you need scheduling, concurrency control, crash recovery and observability. Without infrastructure, agents are **fragile scripts that silently fail, leak processes and produce inconsistent results**.

This dashboard is the observability half of that missing layer: not a wrapper around an LLM, but **DevOps for AI agents** - the gap between "I have a prompt" and "I have reliable automation".

> "I went from 'run a script and hope' to a self-managing fleet of agents with full observability." - the itch this project scratches

- 🏠 **Local-first** - your data never leaves your machine. No cloud dependency, no account, no telemetry.
- ⚡ **Real-time** - a WebSocket event channel updates every open page within ~1 second.
- 🔍 **Failure diagnosis** - one click explains a failed run: exit-code meaning, the run's own log segment, and known-pattern detection (expired auth, missing deps, timeouts, rate limits...). Every run logged, every failure categorized.
- 🚨 **Failed-run alert that matches the KPI** - the Overview alert counts every unacknowledged failure of the last 24h, so it agrees with the `fail_24h` KPI when nothing is acked. It lists the latest 10 and says so (`14 failed run(s) in last 24h (showing latest 10)`); **Ack** acknowledges all of them, including the ones not listed. The KPI stays raw and ignores acks.
- 🖥️ **Multi-terminal console** - up to 6 simultaneous PTY sessions that **survive page refreshes**, with a broadcast bar to ask all agents the same thing.
- 🔗 **Pipe mode** - multi-agent orchestration made visible: chain agents so the output of one becomes the prompt of the next, with an animated flow view, live streaming and visible hand-offs.
- 📅 **A real scheduler view** - if your agents run on plain cron (launchd, crontab), the Supervisor gives them what cron never had: plain-English schedules, next-run countdowns, failure pinning, one-click runs, inline cron editing and enable/disable.
- 📦 **Battle-tested at scale** - born from an ecosystem of 20+ autonomous agents running on a single laptop with zero manual maintenance: the dashboard is how that fleet stays observable.

## Platform support

- **macOS** - fully supported.
- **Linux** - fully supported (validated end-to-end on Ubuntu 24.04 / EC2).
- **Windows** - native for the backend, the Run buttons and recorded runs (the full backend suite runs on a native Windows CI job with Python 3.12; platform-specific tests skip with the contract they cover). The Console terminal needs a Unix PTY, so on native Windows it says so and closes; use WSL2 for it. Note for WSL2: WSL2 shuts a distro down when its last process exits, so run the server in a session you keep open (a terminal window, `tmux`, or a systemd unit with `systemd=true` in `/etc/wsl.conf`).

## Feature tour

| | |
|---|---|
| **Agents** - searchable grid with health scores, trends and one-click run/terminal | ![Agents](docs/img/agents.png) |
| **Board** - work-items kanban (running / pending / failed / done) with retry, cancel and detail panel; Pending cards show priority while execution uses priority then FIFO and the view stays newest-first. Discarded backlog items move to the configurable `Downloads/ToDelete/backlog-deleted/`, never an internal permanent trash. The Review notes column shows only notes that still wait on someone (item open or orphan, or an explicit `decision-pending: <who>` / `## Decisão pendente` marker); notes of closed items sit behind an `Archived (N)` chip, as a read filter that never moves or rewrites a note | ![Board](docs/img/queue.png) |
| **Health** - day×hour activity heatmap (failure-tinted) + worst-first score cards | ![Health](docs/img/health.png) |
| **Supervisor** - clickable KPI filters, "up next" countdowns, cron in plain English | ![Supervisor](docs/img/supervisor.png) |
| **Console** - multi-terminal grid, agent chat sessions that survive refreshes, broadcast bar | ![Console](docs/img/console.png) |
| **Pipe mode** - chain agents with an animated flow view and live-streamed output (~1s latency) | ![Pipe](docs/img/pipe.png) |
| **A2A** - delivery queue, recent handoffs, active discoveries, consumer watermarks, transport drift and worker health, all read through the ecosystem's canonical readers | Built-in `/a2a` page |
| **Pizza Bot Inbox** - long-running threads, unread results and actions waiting for your decision, backed by a loopback DeepAgents/LangGraph sidecar | See [`docs/pizza.md`](docs/pizza.md) |
| **Logs** - live tail with SSE, error highlighting, deep-linkable files | ![Logs](docs/img/logs.png) |

Per-agent observability: 30-day P50/P95/P99 duration percentiles and success-rate charts on every agent page.

## Quick start

Requirements: Python 3.12+, [uv](https://docs.astral.sh/uv/), Node 20+, `sqlite3` CLI (only needed by the bash `bin/record-run`; `bin/record-run.py` needs nothing beyond Python).

<details><summary>Debian/Ubuntu one-liner (including WSL2)</summary>

```bash
sudo apt-get update && sudo apt-get install -y git sqlite3 curl python3-venv
curl -fsSL https://deb.nodesource.com/setup_22.x | sudo -E bash - && sudo apt-get install -y nodejs
curl -LsSf https://astral.sh/uv/install.sh | sh
```
Note: install `python3-venv` (unversioned) - pinning a version like `python3.12-venv` breaks on newer Ubuntu releases that ship a different Python.
</details>

```bash
git clone https://github.com/brunokktro/agent-dashboard.git
cd agent-dashboard

# frontend (build once - FastAPI serves the result)
cd frontend && npm install && npm run build && cd ..

# backend
cd backend && uv sync
DASHBOARD_AGENTS_DIR=~/.kiro/agents uv run uvicorn dashboard.main:app --port 7780
```

Open **http://localhost:7780**. Fresh install with no data? The Overview shows you exactly how to record your first run.

### Recording runs from ANY scheduler

The universal adapter wraps any command and records it (job id, duration, status, exit code, log):

```bash
bin/record-run nightly-backup ./backup.sh
bin/record-run lint-check npm run lint
```

On Windows, or anywhere without bash and the `sqlite3` CLI, use the stdlib twin with the same contract and the same rows: `python bin/record-run.py [--timeout SEC] <job-id> <command> [args...]` (`--timeout` kills the command and every process it started, then exits 124).

Works from cron, launchd, Makefiles, CI, Claude Code hooks. Recorded runs appear everywhere: Overview, Health, heatmap, diagnosis.

### Run it as a KiroCrew app

If you use [KiroCrew](https://kiro.dev/docs/crew/), this dashboard is also packaged as a **Crew App** - the `app.json` at the repo root is the manifest. Installed as an app, it shows up in the Crew sidebar, the backend is spawned and health-checked by the gateway on an automatic port, and **no Node or manual build is needed** - the built UI ships in the repo.

**How the page reaches the backend.** The sidebar page frames the SPA **same-origin through the gateway's signed HTTP proxy**, at `/apps/agent-dashboard/api/ui/`. The gateway forwards `/apps/agent-dashboard/api/<path>` to the backend's `/api/<path>` and signs each request, so the browser never talks to the backend's loopback port. That is what makes the dashboard usable when KiroCrew itself is reached remotely, and it is the only path managed mode accepts: a direct request to the port is refused even with a forged `Host`/`Origin`. The SPA detects the mount once at boot (`frontend/src/lib/backend.ts`) and sends every API call, the live log SSE stream (`/api/logs/stream/<file>`) and the router basename through it, so no page carries its own prefix. The shell and its assets carry a strict `Content-Security-Policy` (`script-src 'self'`, `connect-src 'self'`, `frame-ancestors 'self'`, `object-src`/`base-uri 'none'`), `X-Content-Type-Options: nosniff` and `Referrer-Policy: same-origin`; there is no CORS header.

> **Managed-mode limitation: no terminals.** The KiroCrew proxy carries HTTP and SSE, not WebSocket, and managed mode refuses direct WebSocket upgrades (another local process could forge `Host`/`Origin`). Inside KiroCrew the **Console terminals, the agent-page terminal and the live push-event channel are therefore off**, each with an explicit message. Data still refreshes by polling, the live log tail works over SSE, and Pipe mode works over plain HTTP. Run the dashboard standalone to use terminals.

The Pizza tab works the same way: the backend relays the loopback sidecar under `/api/pizza/ui/` (see [`docs/pizza.md`](docs/pizza.md#same-origin-proxy)).

> **In the App Store:** agent-dashboard is listed in the official catalog, [kirodotdev/KiroCrewApps](https://github.com/kirodotdev/KiroCrewApps) (added in [#46](https://github.com/kirodotdev/KiroCrewApps/pull/46)), pinned to the `release` branch. Install it from the App Store tab: no clone, no Node and no uv on the target machine. The gateway installs the Python requirements into the app's own data dir on first start, and enabling the app registers the `agent-dashboard-troubleshooting` skill, so KiroCrew's diagnose chat knows the install paths, the backend log and the known failures.

**Where the built bundles live.** `main` never tracks build output - it is a source branch. The App Store installs from the **`release`** branch, which is `main` plus one generated commit carrying the built `frontend/dist` and `ui/dist`, so an install needs no Node on the target machine. The root `package.json` is an empty marker that keeps the installer's build step a no-op (see [DECISIONS #14](docs/DECISIONS.md)). That branch is produced, never hand-edited:

```bash
bin/make-release            # build, sanitize, publish release, tag source, verify blob hashes
bin/make-release --dry-run  # build and scan the exact tree without publishing
bin/make-release --dry-run --output /path/to/tree  # preserve that validated tree for an install test
bin/make-release --no-catalog  # publish, but skip the catalog re-pin PR
bin/catalog-repin --version X.Y.Z --ref <release sha> [--dry-run]  # (re)run only the catalog step
```

Before any GitHub write, `make-release` mounts `main` plus both fresh bundles, validates the
required entry points, runs `bin/scan-release` positive controls, then scans both the mounted tree
and a tar archive of it. The staged manifest drops `setup.onEnable` / `onEnableTimeout`: the
release already carries the bundles, and KiroCrew refuses lifecycle hooks on native Windows, so
the source-only build hook must not block enabling a release there. Site-specific customer names
can be supplied without committing them via `RELEASE_DENY_TERMS_FILE=/path/to/terms`.

**Release process**, so every version stays traceable:

1. Bump the version in `app.json`, `backend/pyproject.toml` and `backend/src/dashboard/__init__.py` (a test fails if they drift).
2. `bin/release-notes --save` - writes `docs/releases/<version>.md`: the commits behind the release, grouped by type. That is the internal record.
3. Curate the user-facing entry in [`CHANGELOG.md`](CHANGELOG.md) from it.
4. `bin/make-release` - publishes the `release` branch and creates the `v<version>` git tag on the source commit. An existing tag is never moved: a published version is immutable. Push first: it refuses, before any write, when `origin/main` does not contain the local source.
5. Still inside `bin/make-release`, and only after `verification: ALL MATCH`: the catalog re-pin. It opens (or updates) exactly **one** pull request on [kirodotdev/KiroCrewApps](https://github.com/kirodotdev/KiroCrewApps) that moves `source.ref` of the `agent-dashboard` entry to the new release commit.

**How the catalog re-pin works** (`bin/catalog_repin.py`, CLI `bin/catalog-repin`). It uses only the GitHub REST and Git Data APIs: no clone, no `git push`.

- **Built on upstream, not on the fork.** The branch `agent-dashboard-<version>` in the contributor fork is a commit whose parent is the current upstream `main`, so a fork that is far behind does not matter and the fork's own `main` is never touched.
- **Deduplicated before any write.** Every open and closed PR is read, matched by exact head branch and by `agent-dashboard` in the title or body, and the ref each one pins is read from its head commit. Upstream `main` or a merged PR already pins the ref: no-op. An open PR already pins it: no-op, and the URL is printed. An open PR for the same version with another ref: its branch moves, the PR follows, no new PR. An open PR for another version is left untouched. Right before creating, the exact head is checked once more.
- **Only `source.ref` changes.** The registry is rewritten in the exact form of upstream `tools/format.py` (`json.dumps(indent=2)` plus a newline), reproduced locally and never executed. An upstream file not already in that form is refused instead of reflowed. In an isolated temp dir the tool checks the JSON parses, exactly one app changed and only its `source.ref`, the text diff is one line, the ref is 40-hex, and the file validates against the upstream `schema/authored-registry.schema.json` (data only, when `jsonschema` is installed). It also refuses a ref whose `app.json` declares another version, and a version older than the one `main` pins.
- **Public-content gate.** The PR title, body and commit message pass `bin/scan-release` and a filter for internal terms before they are sent.
- **Verified after writing.** The branch must point at the new commit, the file on it must carry the expected blob SHA and bytes, and the PR head must equal the commit.

`--dry-run` makes zero writes: it runs discovery and dedup, prints the decision, the one-line diff and the checks. `bin/make-release --dry-run` runs the same discovery with the ref still unknown. `--no-catalog` skips the step explicitly. When the catalog step fails after a published release, the release and tag stay as they are, the command exits `3`, and it prints `bin/catalog-repin --version X --ref SHA`. The retry is idempotent: run it again after a success and it is a no-op that prints the PR URL.

Until then (or for development), install from a local clone:

```bash
# third-party apps must be explicitly allowed once, then restart the gateway
#   ~/.kiro/crew/config.json -> "agent": { "apps_allow_third_party": true }
kirocrew app install /path/to/agent-dashboard
kirocrew app enable agent-dashboard
kirocrew restart
```

Open the Crew dashboard and click **Agent Dashboard** in the sidebar. Per-app settings (hide agents you do not operate, site-specific failure hints) live in the host's `data/config.json` - see [Configuration](#configuration).

## Support agent

`agents/dashboard-support` is an agent that installs and troubleshoots **this** project: a `.md` spec plus a kiro-cli `.json` config, with the command-level playbooks under `agents/dashboard-support-data/references/`. Link both files into your ecosystem and it shows up in the dashboard like any other agent, chat and terminal included:

```bash
ln -s "$PWD/agents/dashboard-support.md"   "${DASHBOARD_AGENTS_DIR:-$HOME/.kiro/agents}/"
ln -s "$PWD/agents/dashboard-support.json" "${DASHBOARD_AGENTS_DIR:-$HOME/.kiro/agents}/"
```

### Guided install - local, self-service

You just cloned the repo and something does not work. The agent detects the actual state of the machine (OS incl. WSL2, Python 3.12+, Node 20+, uv, `sqlite3`, whether `frontend/dist` was built, whether `DASHBOARD_AGENTS_DIR` exists and has a `runs.db`, whether the port is free), reports it as a table, and gives you the exact commands in dependency order - runtimes, then the frontend build, then `uv sync`, then the server.

It knows the traps that are not obvious from the outside: `dist/` is gitignored so there is no UI until you build; WSL2 shuts the distro down when its last process exits; `bin/record-run` needs the `sqlite3` CLI; and an empty dashboard on a fresh install is *correct*, because the dashboard consumes artifacts it does not create.

It closes by validating for real - the server up, an HTTP check on `/` that must return HTML and not just any 200, and a throwaway `record-run` that has to appear in the API. An exit code from an intermediate step is never accepted as success.

The detection phase is also a standalone script - run it yourself and paste the output when asking for help anywhere:

```bash
bin/collect-diagnostics
```

It reports platform, runtime versions, build state, ecosystem state, port and server health in one block, treats a missing binary as data rather than a failure, and prints no secrets (environment variables come out as SET/UNSET only).

### Remote troubleshooting - over a chat DM

Hand the agent a Slack user id and it runs the same diagnosis conversationally, asynchronously, in the other person's language (pt-BR, en-US, es - guessed from their profile locale, then mirrored from their reply). It states in the first message that it will wait at most 5 minutes, then waits with a bound instead of hanging.

Which Slack client does the talking is deliberately unspecified: the spec lists the four capabilities it needs (open a DM, post a message, read history since a point, download a file) and you map them to any Slack MCP server configured in your environment. Ids and handles are runtime inputs - the files only ever carry placeholders like `<SLACK_USER_ID>`.

The wait window is a standalone script, usable on its own:

```bash
bin/await-reply --timeout 300 --interval 15 -- <read-new-messages-command> "<CONVERSATION_ID>"
```

It polls your fetch command until it prints something, and separates the three outcomes that matter:

| Exit | Meaning |
|------|---------|
| `0` | reply received - payload on stdout |
| `3` | window closed with no reply - send the closing message and stop |
| `4` | every poll failed - state unknown, do **not** report it as "no reply" |

That last one exists because a failed read reported as silence is a lie that looks like a fact.

## Configuration

Everything is environment-driven - no hardcoded paths.

| Env var | Default | Description |
|---------|---------|-------------|
| `DASHBOARD_AGENTS_DIR` | `~/.kiro/agents` | Root of the observed ecosystem (specs, configs, runner scripts, schedule source) |
| `DASHBOARD_STATE_DIR` | _(unset)_ | Writable root for everything the dashboard writes. Unset: the `agents-state` sibling of `DASHBOARD_AGENTS_DIR`, as before. Set: `DASHBOARD_AGENTS_DIR` is only read and may be a read-only mount - see [Writable state vs the observed dir](#writable-state-vs-the-observed-dir) |
| `DASHBOARD_SCHEDULE_RUNNER_READS_STATE` | `false` | Declare that your scheduler reads `$DASHBOARD_STATE_DIR/schedule.json`. Without it, schedule edits under an explicit state dir are reported as not reaching the runner |
| `DASHBOARD_PORT` | `7780` | HTTP port |
| `DASHBOARD_SUPERVISOR_SERVICE` | _(empty)_ | launchd/systemd service name for supervisor status |
| `DASHBOARD_BIG_LOG_MB` | `50` | Large-log alert threshold |
| `DASHBOARD_STUCK_AFTER_MINUTES` | `30` | Stuck queue item threshold |
| `DASHBOARD_EXCLUDE_AGENTS` | `[]` | Glob patterns of agent names to hide from every view, JSON list (e.g. `'["vendor-*","*-heartbeat"]'`) - useful for vendor-installed agents you do not operate |
| `DASHBOARD_INCLUDE_AGENTS` | `[]` | Allowlist: when set, ONLY agents matching these globs are shown. Exclusions still win |
| `DASHBOARD_UPSTREAM_REPO` | `brunokktro/agent-dashboard` | `owner/name` checked by the header's update button; empty disables the check |
| `DASHBOARD_EXTRA_HINTS` | `[]` | Site-specific failure hints for the run diagnosis, JSON list of `[regex, hint]` pairs matched against the failing run's log (e.g. `'[["corp-sso","SSO expired - re-authenticate"]]'`) - keeps internal tool names out of the code |
| `DASHBOARD_REDIRECTS` | `{}` | Paths this dashboard no longer serves, mapped to where they now live: `{"/old-page": "http://localhost:7781/old-page"}`. Answers 307 so a bookmark never dead-ends. |
| `DASHBOARD_PIZZA_URL` | `http://127.0.0.1:7782` | Loopback-only Pizza Bot sidecar, relayed same-origin under `/api/pizza/ui/` for the `/pizza` tab. Non-loopback values, and values with a path or credentials, are rejected. |

Running under an app host (e.g. as a KiroCrew app) the backend gets a minimal environment, so `DASHBOARD_*` vars cannot reach it. There, the host's per-app settings file is the configuration channel: `$KIROCREW_HOME/apps/agent-dashboard/data/config.json` (editable via the host's `PUT /api/apps/agent-dashboard/config`), accepting `exclude_agents`, `extra_hints`, `big_log_mb`, `stuck_after_minutes`, `job_agent_overrides`, `agent_deps` and `schedule_runner_reads_state` with the same shapes as the env vars, plus `state_location` (below). Recognized keys override the environment; the file is optional.

### Writable state vs the observed dir

Every file the dashboard writes derives from ONE writable root, the state root: `runs.db` and its SQLite side files, `logs/` (ad-hoc run logs, `ack-alerts.json`), `locks/`, `queue/`, `pipe-jobs/`, `backlog/` and the schedule copy. `DASHBOARD_AGENTS_DIR` only feeds reads: agent specs, kiro-cli configs, `scripts/` (runners, A2A scripts) and `scripts/schedule.json`.

| Mode | State root | Notes |
|------|------------|-------|
| Standalone, `DASHBOARD_STATE_DIR` unset | `<agents_dir>/../agents-state` | Unchanged default, shared with the ecosystem's runners. Schedule edits still write `scripts/schedule.json` in place |
| Standalone, `DASHBOARD_STATE_DIR` set | that dir | `agents_dir` can be read-only |
| KiroCrew app, no config | `$KIROCREW_HOME/apps/$KIROCREW_APP_NAME/data` | The app's own data dir: a read-only `~/.kiro/agents` mount works with zero config |
| KiroCrew app, `"state_location": "ecosystem"` | `<agents_dir>/../agents-state` | Back to observing the ecosystem's own `runs.db`, queue and logs (needs that dir writable) |

The host config file accepts only `state_location` (`app-data` or `ecosystem`), never a path: that file is editable from the app UI, and a free path there would let the UI point writes anywhere on the host. A path comes only from the operator's environment (`DASHBOARD_STATE_DIR`), which wins over the host default.

**What a separate state root means.** It is the dashboard's own state. Runs your runners record into the ecosystem's `agents-state/runs.db` do not show up in it, items enqueued here are not seen by the ecosystem's dispatcher, and canceling an A2A item is refused (the canonical `queue_lifecycle.py` arbitrates the ecosystem queue and writes the audit under `agents_dir`). Use `state_location: ecosystem`, or set `DASHBOARD_STATE_DIR` to the dir your runners use, when you want the shared view.

**Schedule.** With an explicit state root, `scripts/schedule.json` is never written. The first toggle or cron edit copies it atomically to `<state root>/schedule.json`, and from then on the dashboard reads and edits that copy. Your scheduler keeps reading the source, so the edit does NOT change what runs: the toggle/cron response carries `applies_to_runner: false` with a warning, `capabilities.schedule_edits_reach_runner` is `false`, and the Overview raises a warning while the copy differs from the source. To make edits effective, point the scheduler at the state copy and set `schedule_runner_reads_state: true`, or apply the change to the source yourself.

## Runner scripts - the two optional execution hooks

Fastest path: `bin/init-ecosystem` scaffolds them for you (and can install the service unit). It is non-destructive - an existing file is reported and skipped, never overwritten:

```bash
bin/init-ecosystem             # report what is missing; writes nothing
bin/init-ecosystem --runners   # scaffold run-agent.{sh,py} + run-scheduled.{sh,py} (+ empty schedule.json)
bin/init-ecosystem --service   # launchd (macOS) or systemd --user (Linux) unit, so it survives a reboot
bin/init-ecosystem --all       # both
bin/init-ecosystem --runners --force   # refresh the templates, moving yours to <file>.bak-<timestamp>
```

Works the same on a **fresh clone and on an install you already have running** - if you cloned before this script existed, `git pull` and run it. Re-running is safe: existing files are reported as `KEPT` and never silently overwritten; `--force` backs yours up first, so nothing is ever lost.

The scaffolded runners assume kiro-cli and wrap each run with `bin/record-run` (`.sh`) or `bin/record-run.py` (`.py`), which is what makes it appear in the dashboard - edit the `RUN=` line (`.sh`) or `build_run()` (`.py`) for your own setup.

**Which runner the Run button uses** is decided by platform, never guessed:

| Platform | Agent Run | Job Run |
|----------|-----------|---------|
| macOS / Linux | `run-agent.sh` if present (unchanged), else `run-agent.py` | `run-scheduled.sh` if present, else `run-scheduled.py` |
| Windows | `run-agent.py` only - a `.sh` is never executed | `run-scheduled.py` only |

A `.py` runner is started as `<the dashboard's python> run-agent.py ...`, so it needs no exec bit and no shebang. On native Windows, without bash, copy the two templates by hand: `copy scripts\runners\*.py %USERPROFILE%\.kiro\agents\scripts\`. `run-scheduled.py` starts a job script by type: `.py` with Python, `.ps1` with PowerShell, `.sh` on POSIX only (on Windows it exits 126 naming the `.py`/`.ps1` to provide), anything else directly.

### Starter agents and jobs - so day one is not empty

A fresh install observes an empty ecosystem and therefore looks dead. `bin/install-starters` gives it a heartbeat and a routine, with work that is actually useful:

```bash
bin/install-starters             # show what would be installed
bin/install-starters --scripts   # heartbeat (every 15 min) + log-hygiene (weekly) - no LLM needed
bin/install-starters --agents    # failure-triage + dashboard-support (need kiro-cli)
bin/install-starters --all
```

`heartbeat` verifies the server serves the app (200 **and** HTML) and that the API reads your ecosystem, which also means the Overview, heatmap and health score have real data from the first quarter hour. `log-hygiene` compresses logs past the large-log threshold and never deletes. `failure-triage` diagnoses the last 24h of failures through the dashboard's own `/diagnose` endpoint. Schedule entries are merged, so a job id you already have is never rewritten.

Details and how to write your own: [`starters/README.md`](starters/README.md). Anything tied to a system only you can reach (internal account tooling, a private API) belongs in your own ecosystem rather than a public repo - the starters ship the shape, you keep the specifics.

### Scoping which agents you see

A shared agents directory (`~/.kiro/agents` is the default) usually holds agents installed by other tools too. Two ways to narrow it, and they compose:

| Approach | How | When |
|----------|-----|------|
| Separate ecosystem | `DASHBOARD_AGENTS_DIR=~/my-agents` | full isolation - its own `runs.db`, queue and schedule |
| Filter a shared dir | `DASHBOARD_INCLUDE_AGENTS='["my-*","ops-*"]'` (allowlist) and/or `DASHBOARD_EXCLUDE_AGENTS='["Vendor*"]'` (denylist) | keep one ecosystem, hide what you do not operate |

An allowlist usually beats chasing a growing denylist. Exclusions win over inclusions, so you can allow a broad pattern and still carve out exceptions.

### Update check

The header has a **version button**: click it and the dashboard compares your version against the upstream repo's `app.json`. It only calls out when you click - there are no background network requests - and a check that fails says so instead of claiming you are up to date. Point it at your own fork with `DASHBOARD_UPSTREAM_REPO=owner/name`, or set it empty to disable the check entirely.

The rest of this section is the contract, if you would rather write them yourself.

The dashboard **observes** your ecosystem; it does not ship an agent runtime. The two "run" buttons delegate to scripts that live in YOUR ecosystem, at `$DASHBOARD_AGENTS_DIR/scripts/`:

| Script | Called by | Contract |
|--------|-----------|----------|
| `run-agent.sh <agent-name> run --no-interactive` (or `run-agent.py`, see the table above) | the Run button on an agent | executes the agent once; stdout/stderr are captured to `logs/adhoc-<agent>-<stamp>.log`. `<agent-name>` is the filename stem (the dashboard identity); when the agent's `.json` config carries a different internal `name`, it arrives as the `AGENT_CLI_NAME` env var - use it for `kiro-cli chat --agent`, since kiro-cli resolves by the internal name |
| `run-scheduled.sh <job-id> <script> <timeout-sec>` (or `run-scheduled.py`) | the Run button on a scheduled job | executes the job the same way the scheduler would (and should record the run into `runs.db`, e.g. via `bin/record-run`) |

Both runners get `DASHBOARD_AGENTS_DIR` (where to read specs and scripts), `DASHBOARD_STATE_DIR` (the state root, where the dashboard reads `runs.db`) and `DASHBOARD_DIR` (defaults to the running checkout, for `bin/record-run`). Record into the state root - `AGENTS_DIR="$DASHBOARD_STATE_DIR" bin/record-run ...` - or the run lands somewhere the dashboard never reads; the scaffolded runners do this. No child the dashboard starts (runners, Pipe chains, terminals) inherits the gateway credential `KIROCREW_PROXY_SECRET` or anything derived from it.

If a script is absent, the Run buttons render **disabled**, with a tooltip naming the file you need - the API also answers `503` naming the runner this platform expects (`run-agent.py` on Windows) for anyone calling it directly. Everything else (Overview, Health, Logs, Queue, diagnosis) works without them. A minimal `run-agent.sh` for kiro-cli users:

```bash
#!/usr/bin/env bash
# $DASHBOARD_AGENTS_DIR/scripts/run-agent.sh
exec kiro-cli chat --agent "${AGENT_CLI_NAME:-$1}" --no-interactive
```

Wrap it with `AGENTS_DIR="$DASHBOARD_STATE_DIR" bin/record-run "$1" ...` if you also want the run to land in `runs.db`. `bin/record-run.py --timeout SEC` kills the command and every process it started (its process group; `taskkill /T` on Windows), then exits 124.

## Data contracts

The dashboard reads the artifacts below. `scripts/schedule.json` and `*.md`/`*.json` live under `DASHBOARD_AGENTS_DIR`; `runs.db`, `queue/` and `locks/` live under the state root (see [Writable state vs the observed dir](#writable-state-vs-the-observed-dir)):

| Artifact | Shape |
|----------|-------|
| `runs.db` | SQLite table `runs(job_id, started_at, duration_sec, status, exit_code, log_path)` - auto-created if missing |
| `queue/{pending,running,done,failed}/*.json` | Work items: `{id, agent, input, priority, created, status}` |
| `scripts/schedule.json` | `{"jobs": [{id, script, cron, timeout_sec, enabled}]}` |
| `locks/*.lock` | PID files marking running agents |
| `*.md` | Agent specs with YAML frontmatter (`name`, `description`) |
| `*.json` | kiro-cli agent configs (enables chat/terminal for that agent) |

## Architecture

```mermaid
flowchart LR
    subgraph Browser["🖥️ Your browser"]
        UI["React 19 · Tailwind · shadcn/ui<br/>TanStack Query · xterm.js · Recharts"]
    end

    subgraph Server["⚙️ FastAPI backend (localhost)"]
        API["REST API<br/>/api/*"]
        WS["WebSocket<br/>events · terminals"]
        SSE["SSE<br/>live log tail"]
        DS["Typed datastore adapter"]
        PIPE["Pipe runner<br/>PTY-streamed agent chains"]
    end

    subgraph Ecosystem["📁 Your agent ecosystem (files)"]
        DB[("runs.db<br/>SQLite")]
        Q["queue/*/·json"]
        SCHED["schedule.json"]
        LOCKS["locks/*.lock"]
        SPECS["agents *.md / *.json"]
        LOGS["logs/*.log"]
    end

    UI <--> API & WS & SSE
    API --> DS
    WS --> DS
    PIPE -->|"kiro-cli chat"| AGENTS["🤖 your agents"]
    DS -->|read| DB & Q & SCHED & LOCKS & SPECS
    SSE -->|follow| LOGS
    DS -.->|"only writes:<br/>queue moves · acks"| Q
```

## Testing philosophy

```bash
cd backend && uv run pytest && uv run ruff check src tests
```

- **Real artifacts, no mocks** - fixtures build a miniature ecosystem in a temp dir: a real SQLite `runs.db`, real queue JSON files, real markdown specs. Mocks mask type errors and schema drift; real files catch them.
- **Property-based invariants** (Hypothesis) - e.g. the health score must stay within 0-100 for ANY run history the generator can invent.
- **Regression-bug-first** - every bug found in real use becomes a failing test before the fix (e.g. queue files whose name differs from the item id, YAML folded descriptions, sort-by-insertion-order assumptions).
- **Fixtures must mirror real-world variance** - the one bug that escaped had a fixture sharing the same assumption as the code. Lesson encoded in the suite.

## Built-in documentation

The **Help tab** inside the app is a full user guide: sidebar navigation, per-feature walkthroughs with screenshots, an onboarding section for Kiro CLI / Claude Code users, the data contracts, and an exit-code cheat-sheet for the failure diagnosis.

## Demo ecosystem - regenerate the screenshots

All screenshots in this README (and in the in-app Help) come from a **generic, deterministic demo ecosystem** - never from anyone's real agents. `demo/seed-demo.py` rebuilds it from scratch:

```bash
python3 demo/seed-demo.py            # writes to demo/demo-agents/ (gitignored)
python3 demo/seed-demo.py /tmp/demo  # or anywhere else
```

It creates 12 fictional agents with specs, configs, a `runs.db` with ~2,300 runs derived from each agent's real cron cadence walking backwards from now, schedule, queue items and logs. Deterministic (fixed seed) and self-checking: it asserts that no run lands in the future - a future-stamped run once rendered `-5358s ago` in a published screenshot, and the assert keeps that bug from coming back.

To capture against it, point the server at the demo tree and use a viewport of 1400x860:

```bash
cd backend
DASHBOARD_AGENTS_DIR=../demo/demo-agents uv run uvicorn dashboard.main:app --port 7781
```

Screenshots land in `docs/img/` AND `frontend/public/help/` (copy first, then `npm run build` - the Help tab serves from `dist/`).

## Notable design details

- **Failure diagnosis** isolates the failing run's own log window (by timestamp) and matches known patterns - expired auth, missing dependencies, PATH issues, rate limits, timeouts - into "probable cause" hints.
- **Terminal sessions are durable**: each PTY lives server-side keyed by session id; a page refresh reattaches and replays recent output. Detached idle shells expire after 15 minutes; a foreground command or agent remains alive for up to 8 hours.
- **Pipe jobs are durable too**: persisted to disk, they survive backend restarts and are reported honestly as `lost` if their process died with the server.
- **Directory is the source of truth** for queue state - the JSON `status` field is display-only.
- **Everything real-time** falls back gracefully: if the WebSocket drops, 10s polling keeps the UI honest.

## Related projects

- [Kiro CLI](https://kiro.dev) - the agentic CLI this dashboard was built around
- [KiroCrew](https://github.com/kirodotdev/kirocrew) - multi-agent crews; complements this dashboard (we observe, they orchestrate)

## Roadmap

- [ ] AI-assisted log enrichment on the diagnosis panel
- [ ] Chat companions for script-based agents
- [ ] Pluggable datastore adapters (other run recorders)

## Local and public branches

This repository has two lines of history, on purpose:

| Branch | What it is | Pushed to GitHub? |
|---|---|---|
| `main` | the **local** build: integrations and paths specific to one ecosystem | **never** |
| `public` | what is published here | yes, as `main` on GitHub |

A local `pre-push` hook refuses every push that does not come from `public`, so `git push`,
`git push --all` and `git push origin main` all fail by design.

**To publish a change:**

```bash
git switch public                  # or use a worktree, to keep the local build running
git cherry-pick <commit>           # only commits that are safe to share
git show --stat HEAD               # review: no local paths, names or internal data
git push origin public:main
```

Anything that exists only on `main` never passes through `public`. The hook lives in
`.git/hooks/pre-push`; it is not versioned, so a fresh clone does not have it.

## License

[MIT](LICENSE)
