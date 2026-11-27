import { useEffect, useState } from "react"
import {
  Activity, Bot, GitBranch, HeartPulse, ListTodo, Mail, Network, Rocket,
  ScrollText, Settings2, SquareTerminal, Zap,
} from "lucide-react"
import { usePageTitle } from "@/lib/title"
import { uiAssetPath } from "@/lib/backend"

interface Sub { id: string; title: string; body: React.ReactNode; img?: string }
interface Section { id: string; title: string; icon: React.ElementType; subs: Sub[] }

const P = ({ children }: { children: React.ReactNode }) => (
  <p className="text-sm leading-relaxed text-muted-foreground">{children}</p>
)
const K = ({ children }: { children: React.ReactNode }) => (
  <code className="rounded bg-muted px-1.5 py-0.5 text-xs">{children}</code>
)
const UL = ({ items }: { items: React.ReactNode[] }) => (
  <ul className="list-disc space-y-1.5 pl-5 text-sm text-muted-foreground">
    {items.map((it, i) => <li key={i}>{it}</li>)}
  </ul>
)

const SECTIONS: Section[] = [
  {
    id: "getting-started", title: "Getting started", icon: Rocket,
    subs: [
      {
        id: "what-is", title: "What is this?",
        body: (
          <>
            <P>A local-first observability dashboard for AI agent ecosystems. It watches the
            artifacts your agent scheduler already produces (a SQLite runs database, queue
            folders, a schedule file) and turns them into live views: what ran, what failed,
            what is queued, and when everything happens.</P>
            <P>It is a <b>consumer</b>: it never modifies your agents. The only writes are
            queue actions (retry/cancel/enqueue) and alert acknowledgements.</P>
          </>
        ),
      },
      {
        id: "onboarding", title: "I already have agents (Kiro CLI / Claude Code)",
        body: (
          <>
            <UL items={[
              <>Run it locally - that is the intended model. Your agent data are local files;
              the dashboard reads them from disk. No cloud, no account, no telemetry.</>,
              <><b>Kiro CLI users:</b> point <K>DASHBOARD_AGENTS_DIR=~/.kiro/agents</K>. Agents
              (markdown specs with YAML frontmatter + JSON configs) appear immediately, and the
              Console can chat with any agent that has a JSON config.</>,
              <><b>Run history:</b> the dashboard reads a <K>runs</K> table from
              <K>runs.db</K>. If the file does not exist, it is created empty on first use -
              the app works from day zero. To populate it, record your runs (see data
              contracts below) from whatever scheduler you use (cron, launchd, Claude Code
              hooks).</>,
              <><b>Universal adapter - <K>bin/record-run</K>:</b> wrap ANY command and it gets
              recorded (job id, duration, status, exit code, log). Works with cron, launchd,
              Claude Code hooks, Makefiles: <K>record-run nightly-backup ./backup.sh</K>. Runs
              recorded this way show up everywhere: Overview, Health, heatmap, diagnosis.</>,
            ]} />
          </>
        ),
      },
      {
        id: "contracts", title: "Data contracts",
        body: (
          <UL items={[
            <><K>runs.db</K> - SQLite, table <K>runs</K>: <K>job_id, started_at, duration_sec,
            status, exit_code, log_path</K></>,
            <><K>queue/pending|running|done|failed/*.json</K> - work items with
            <K>id, agent, input, priority, created, status</K></>,
            <><K>scripts/schedule.json</K> - <K>{"{jobs: [{id, script, cron, timeout_sec, enabled}]}"}</K></>,
            <><K>locks/*.lock</K> - PID files marking running agents</>,
            <><K>*.md</K> - agent specs with YAML frontmatter (<K>name</K>, <K>description</K>)</>,
            <><K>*.json</K> - bare kiro-cli agent configs (with <K>name</K> + <K>tools</K>) are
            first-class agents too; an .md + .json pair counts once</>,
          ]} />
        ),
      },
      {
        id: "starters", title: "Starters - so day one is not empty",
        body: (
          <UL items={[
            <><K>bin/install-starters --all</K> installs a small routine that does real work:
            <K>heartbeat</K> (every 15 min - checks the server serves the app and the API reads
            your ecosystem, and gives these charts data immediately), <K>log-hygiene</K> (weekly -
            compresses logs past the threshold, never deletes), plus the <K>failure-triage</K>,
            <K>backlog-reviewer</K> and <K>dashboard-support</K> agents.</>,
            "The two scheduled ones are plain shell scripts - no LLM, no kiro-cli. The agents need kiro-cli.",
            "Schedule entries are merged: a job id you already have is never rewritten, and existing files are kept (--force backs yours up first).",
            "They double as templates. Anything tied to a system only you can reach belongs in your own ecosystem, not in a public repo.",
          ]} />
        ),
      },
      {
        id: "keep-running", title: "Keep it running (and enable the Run buttons)",
        body: (
          <UL items={[
            <>One command sets up both: <K>bin/init-ecosystem --all</K> writes the two runner
            scripts the Run buttons need and installs a service unit (launchd on macOS,
            systemd --user on Linux) so the dashboard comes back after a reboot.</>,
            <>It is non-destructive: an existing file is reported as <K>KEPT</K> and never
            overwritten, so running it twice is safe. Without arguments it only reports what
            is missing.</>,
            "Run buttons stay disabled until the runners exist - the dashboard observes your ecosystem, it does not invent how your agents are executed.",
            <>WSL2 note: the distro shuts down when its last process exits - keep a session
            open (<K>tmux</K>) or set <K>systemd=true</K> in <K>/etc/wsl.conf</K>.</>,
          ]} />
        ),
      },
      {
        id: "settings", title: "Settings",
        body: (
          <UL items={[
            <>Everything is environment-driven: <K>DASHBOARD_AGENTS_DIR</K> (which ecosystem to
            observe), <K>DASHBOARD_PORT</K>, <K>DASHBOARD_EXCLUDE_AGENTS</K> (glob patterns to hide
            agents you do not operate), <K>DASHBOARD_EXTRA_HINTS</K> (site-specific failure hints
            for the diagnosis).</>,
            <><b>Seeing agents that are not yours?</b> A shared agents dir also holds agents
            installed by other tools. Either point <K>DASHBOARD_AGENTS_DIR</K> at a dedicated
            directory (full isolation), or filter the shared one with
            <K>DASHBOARD_INCLUDE_AGENTS</K> (allowlist - usually easier) and
            <K>DASHBOARD_EXCLUDE_AGENTS</K> (denylist). Exclusions win over inclusions.</>,
            <>The version button in the header checks the upstream repo for a newer release -
            only when you click it, so nothing phones home in the background. A failed check
            reports as failed, never as "up to date". Aim it at your fork with
            <K>DASHBOARD_UPSTREAM_REPO</K>, or set it empty to turn it off.</>,
            <>Running as a KiroCrew app, use the per-app settings file instead - the host writes
            <K>data/config.json</K> and the same keys (<K>exclude_agents</K>, <K>extra_hints</K>,
            thresholds) override the environment.</>,
            "The README's Configuration table is the complete reference.",
          ]} />
        ),
      },
      {
        id: "kirocrew", title: "Run it inside KiroCrew",
        body: (
          <UL items={[
            "This dashboard is also a KiroCrew app: install it from the App Store registry (or from a local clone) and it appears in the sidebar.",
            <>One-click by design: the built UI ships in the repo, so the install needs no Node on
            your machine; the backend spawns on an automatic port with a <K>/healthz</K> check.</>,
            "The sidebar page frames the dashboard same-origin through the KiroCrew HTTP proxy, so it works locally and remotely. The proxy carries HTTP and SSE (live log tail included) but not WebSocket: terminals and live push events are off there, and pages refresh by polling. Run it standalone to use terminals.",
          ]} />
        ),
      },
    ],
  },
  {
    id: "overview", title: "Overview", icon: Activity,
    subs: [
      {
        id: "overview-tour", title: "Home base tour", img: "/help/overview.png",
        body: (
          <UL items={[
            "Top cards: all-time runs, last-24h successes/failures, and what is running right now.",
            "The 7-day chart shows daily volume - green stacked with red failures.",
            "Agent cards are sorted smartly: running first, then most recently active. The home shows the top 6; the Agents tab has everyone.",
          ]} />
        ),
      },
      {
        id: "alerts", title: "Failure alerts & diagnosis",
        body: (
          <UL items={[
            "Every failed run in the last 24h is listed with when it happened, how long it ran, and the exit code.",
            <><b>diagnose</b> opens an instant explanation: what the exit code means (124 =
            timeout, 127 = command not found, 137 = out of memory…) plus the relevant error
            lines extracted from the log.</>,
            <><b>view log →</b> jumps to the Logs page with the right file already open.</>,
            "Ack hides an alert batch until a NEW failure happens.",
          ]} />
        ),
      },
    ],
  },
  {
    id: "agents", title: "Agents", icon: Bot,
    subs: [
      {
        id: "agents-tab", title: "Agents tab", img: "/help/agents.png",
        body: (
          <UL items={[
            "Searchable grid of every agent, with facet chips: Running, Scheduled (has a cron job), Chat-ready (has a kiro-cli JSON config).",
            "The whole card is clickable - it opens the agent's page. The inner buttons act on the agent without navigating.",
            "Play button triggers a background run; the card glows blue while running. It renders DISABLED when your ecosystem has no runner for this platform (scripts/run-agent.sh, or run-agent.py, which is the only one Windows runs) - the tooltip names the file, and `bin/init-ecosystem --runners` scaffolds it (non-destructive: it never overwrites an existing file).",
            "Terminal icon (chat-ready agents) jumps straight to that agent's page with the terminal already open.",
          ]} />
        ),
      },
      {
        id: "agent-detail", title: "Agent detail page",
        body: (
          <UL items={[
            "KPIs: health score (7-day success rate), total runs, failures, average duration, last run.",
            <>Duration percentiles (30d): <b>P50</b> is the typical run; <b>P95/P99</b> are the
            slow outliers. P99 growing while P50 stays flat = something is intermittently slow.</>,
            <><b>CLI</b> copies <K>kiro-cli chat --agent NAME --trust-all-tools</K>.
            <b> Terminal</b> opens an embedded session already connected to the agent.</>,
          ]} />
        ),
      },
    ],
  },
  {
    id: "board", title: "Board", icon: ListTodo,
    subs: [
      {
        id: "board-tabs", title: "Two views in one",
        body: (
          <UL items={[
            "'Work items': the runtime kanban below.",
            "'Backlog & Review notes': planning items from backlog/*.md (with autonomy badges: autonomous / review / blocked) and the review-notes flow, plus completed items.",
            "Review notes are the history of their item: by default the column shows only what still waits on someone (open or orphan items, or a pending decision), and 'Archived (N)' expands the notes of closed items.",
          ]} />
        ),
      },
      {
        id: "board", title: "The work-items kanban", img: "/help/queue.png",
        body: (
          <UL items={[
            "Four columns - Running, Pending, Failed, Done (24h) - each scrolling independently.",
            "Click any card for the full detail panel (complete input, result/error, timestamps, actions).",
            "Failed cards preview the error inline; hover shows quick Retry/Cancel.",
            "Enqueue: pick the agent from a dropdown, describe the task, set priority - done.",
            "Pending executes by priority (high, medium, low), then FIFO inside each priority. The board stays newest-first for scanning; high and low cards carry text badges, while the default medium stays quiet.",
          ]} />
        ),
      },
      {
        id: "backlog-reader", title: "Backlog reader & decisions",
        body: (
          <UL items={[
            "Click any backlog or review-note card to open the reader: side table of contents with scroll-spy, J/K (or arrows) to move between items, and the file path one click away.",
            "Review notes carry a decision bar: Approve flips the item's autonomy to auto (applied on the agent's next run), Discuss saves your feedback into the note for regeneration, Reject stops it.",
            "Backlog items expose the autonomy switch (auto / review / blocked) and a soft Delete - items move to Downloads/ToDelete/backlog-deleted/, nothing is destroyed.",
            "Drag and drop cards in the 'Active backlog' column to reorder them - the order persists in each file's frontmatter and survives a refresh.",
            "Running and Failed columns appear when an item carries state: running or state: failed in its frontmatter - written by whoever executes it, through POST /api/backlog/state. The item never moves on disk, so its note, order and history stay attached.",
            "The full loop: backlog-reviewer writes the note, you decide here (Approve flips the item to auto), an executor picks it up and marks it running, then done or failed. The agent proposes, the human approves - always in that order.",
            "'Propose item' puts YOUR work on the board without leaving the UI. It always enters as review - the API refuses to let the creator pick auto, so the review step stays real even for your own items.",
            "The owner field lists the agents this dashboard discovered (the same list the Enqueue dialog uses), with 'no owner yet' as a first-class choice - a proposal often precedes deciding who runs it. On a fresh install with no agents discovered it becomes a plain field, so it is never an empty dropdown.",
          ]} />
        ),
      },
    ],
  },
  {
    id: "health", title: "Health & Observability", icon: HeartPulse,
    subs: [
      {
        id: "heatmap", title: "Activity heatmap", img: "/help/health.png",
        body: (
          <UL items={[
            "Columns = hour of day, rows = day of week, last 30 days. Green intensity = run volume; red tint = failures concentrated there.",
            "Hover any cell: the info bar above the grid shows exact counts and success rate for that hour.",
            "Use it to spot patterns: a red block at Sunday 8am means something scheduled there keeps breaking.",
          ]} />
        ),
      },
      {
        id: "scores", title: "Health scores",
        body: (
          <UL items={[
            "Score = success rate over the last 7 days. Green ≥90%, amber ≥70%, red below.",
            "Cards are sorted worst-first so problems surface. Click a card to open the agent.",
          ]} />
        ),
      },
    ],
  },
  {
    id: "supervisor", title: "Supervisor", icon: Settings2,
    subs: [
      {
        id: "command-center", title: "Command center", img: "/help/supervisor.png",
        body: (
          <UL items={[
            "The 4 big numbers are FILTERS - click 'Failing' to isolate broken jobs; click again to clear.",
            "'Up next' chips show the next scheduled runs with a live countdown.",
            "Schedules are written in plain English ('At 08:00, Monday through Friday'); the raw cron lives in the side panel.",
            "Click any job card for details + Run now. Jobs whose last run failed are pinned first.",
          ]} />
        ),
      },
    ],
  },
  {
    id: "console", title: "Console & Pipe mode", icon: SquareTerminal,
    subs: [
      {
        id: "multi-terminal", title: "Multi-terminal", img: "/help/console.png",
        body: (
          <UL items={[
            "Up to 6 terminals side by side. 'Plain shell' or pick an agent - agent sessions open kiro-cli chat automatically with tool confirmations off.",
            <><b>Sessions survive refresh:</b> the server keeps a detached idle shell for 15
            minutes and a foreground command or agent for up to 8 hours, replaying recent
            output when you reconnect. The X button and <K>/quit</K> end the session; an app
            update or backend restart also ends in-memory terminals.</>,
            "Broadcast bar (2+ terminals): type once, Enter, and the text goes to ALL sessions - ask several agents the same thing simultaneously.",
          ]} />
        ),
      },
      {
        id: "pipe", title: "Pipe mode (agent → agent)", img: "/help/pipe.png",
        body: (
          <>
            <P>Chain up to 4 agents: your prompt goes to agent 1; its full answer becomes the
            prompt of agent 2, and so on. The flow view animates the hand-off (glowing node =
            running, with elapsed timer), output STREAMS live (~1s latency) so you watch the
            agent working, and each step shows exactly what it received from the previous one.
            Jobs survive page refreshes and even backend restarts (persisted server-side).
            Great for review chains ("builder-agent creates it, then review-agent audits it").</P>
            <div className="mt-2 flex items-center gap-2 text-xs text-muted-foreground">
              <GitBranch className="size-3.5" /> Console → Pipe mode button
            </div>
          </>
        ),
      },
    ],
  },
  {
    id: "a2a", title: "A2A", icon: Network,
    subs: [
      {
        id: "a2a-observability", title: "Inter-agent delivery, from disk",
        body: (
          <>
            <P>The A2A tab reads the same canonical handoff and discovery state that agents use.
            It does not maintain a second parser or invent delivery status.</P>
            <UL items={[
              "Queue cards separate A2A items from the whole shared queue and show pending, running, done and failed counts.",
              "Recent handoffs show sender, recipient, topic, status and age. Discoveries show who should consume each announcement and which consumers are behind their watermark.",
              "Drift means an open handoff exists in the audit log but no matching delivery item exists in the queue. That request cannot run until the transport state is repaired.",
              "Worker health shows the last delivery cycle, how many items it started and the latest worker error. A later healthy cycle clears the warning without erasing the history.",
              "Every status uses an icon and a word. Color is supplementary, so stale, failed and pending remain distinguishable without color.",
            ]} />
          </>
        ),
      },
    ],
  },
  {
    id: "pizza", title: "Pizza Inbox", icon: Mail,
    subs: [
      {
        id: "pizza-tab", title: "A mail client for long-running agents",
        body: (
          <>
            <P>The Pizza tab embeds a local Pizza Bot sidecar (<code>127.0.0.1:7782</code>, relayed
            same-origin under <code>/api/pizza/ui/</code> so it also works through KiroCrew) and
            works like email, not chat: your agents take minutes or hours, so nobody sits on an
            open thread. Address a message to an agent with the <b>To</b> field, hit send, and
            close the lid.</P>
            <UL items={[
              <><b>Send → Sent.</b> The conversation files itself under the <b>Sent</b> folder and
              the pane closes. The <b>Waiting</b> filter counts what is still out, and each badge says
              where the letter is: <i>Queued for X · 2 ahead</i> while it waits its turn, then
              <i>X is working · 3m</i> once the agent picked it up.</>,
              <><b>Reply → Inbox.</b> When the agent answers, the thread returns to the inbox as
              unread with the whole exchange threaded like a mail conversation. A reply that needs
              your input lands in <b>Action Required</b> instead.</>,
              <><b>Reply again → it leaves again.</b> Opening the thread preselects the agent in
              the To field; sending re-files it under Sent and the cycle repeats.</>,
              <>Multi-select: the checkbox button next to the filters turns on selection mode for
              bulk delete. Two pickers select in one go by date (<i>Today</i>, <i>This week</i>,{" "}
              <i>This month</i>, <i>Before this month</i>) and by read state, inside the current
              filter or folder; the windows follow the list's own date groups, so the count matches
              the headers. Pinned and still-waiting conversations are never picked - tick them by hand.</>,
            ]} />
            <P>Messages <b>to the Pizza Bot itself</b> are a normal streaming chat - mail semantics
            apply only to agent handoffs. If the tab shows a banner instead of the inbox, the
            sidecar is not running: see <code>docs/pizza.md</code> for the service, and{" "}
            <code>integrations/pizza-bot/</code> for the bridge patch a fresh Pizza Bot checkout
            needs before agents can reach it.</P>
          </>
        ),
      },
    ],
  },
  {
    id: "logs", title: "Logs", icon: ScrollText,
    subs: [
      {
        id: "live-tail", title: "Live tail", img: "/help/logs.png",
        body: (
          <UL items={[
            "Pick a file on the left; it streams live on the right (new lines within 1 second).",
            "Errors are red, warnings amber, successes green. 'Pause follow' stops auto-scroll.",
            <>The URL carries <K>?file=name.log</K> - links from failure alerts land here with
            the right file open, you can bookmark/share a specific log, and leaving the app then
            returning reopens that exact file.</>,
          ]} />
        ),
      },
    ],
  },
  {
    id: "extras", title: "Real-time & shortcuts", icon: Zap,
    subs: [
      {
        id: "realtime", title: "Real-time updates",
        body: (
          <P>A WebSocket event channel watches runs, work items and locks server-side. When a run
          finishes or an agent starts, every open page updates in about 1 second - no refresh.
          If the connection drops it reconnects with backoff; 10s polling remains as a safety
          net.</P>
        ),
      },
      {
        id: "when-stuck", title: "When something looks broken",
        body: (
          <UL items={[
            <><K>bin/collect-diagnostics</K> prints the whole picture in one paste-able block -
            platform, runtime versions, whether the build exists, which ecosystem is being read,
            the port, whether the server answers. It contains no secrets (environment variables
            come out as SET/UNSET), so it is safe to hand to anyone helping you.</>,
            <><K>bin/sweep</K> drives this running server the way a browser does and asserts
            every endpoint, every page route and the Help images. It catches what a unit test
            cannot - a route that shadows a page, a payload the UI does not expect.</>,
            <>Liveness is <K>/healthz</K> (it also reports the port actually bound). Not
            <K>/health</K> - that path belongs to the Health page, and an API route there used
            to answer JSON to anyone who reloaded it.</>,
            <>An empty dashboard on a fresh install is correct, not broken: it observes
            artifacts it does not create. <K>bin/install-starters --all</K> gives it a routine.</>,
            "Failed runs: open the failing run and read the diagnosis - it isolates that run's own log window, translates the exit code and matches known failure patterns.",
          ]} />
        ),
      },
      {
        id: "shortcuts", title: "Shortcuts",
        body: (
          <UL items={[
            <><K>Cmd+K</K> / <K>Ctrl+K</K>: command palette - jump to any page or agent.</>,
            "Moon/Sun icon: dark mode (remembered between visits).",
          ]} />
        ),
      },
      {
        id: "statuses", title: "What a run's status means",
        body: (
          <UL items={[
            <><K>success</K> / <K>failed</K> - the exit code was zero, or it was not.</>,
            <><K>degraded</K> - the run exited abnormally BUT delivered its work, proven
            deterministically (it wrote a <K>run-outcomes/&lt;job&gt;.json</K> during the run,
            pointing at an evidence file also touched during the run). Never inferred from an
            agent's own opinion of itself. Use it for a partial result - one source of five
            failed and will be retried - so self-healing stops being counted as breakage.</>,
            <><K>skipped</K> - a pre-flight condition was not met (expired credentials, a
            dependency down), so the job chose not to run. Distinct from failing, and it must
            not drag the health score down.</>,
            <><K>timeout</K> - killed at <K>timeout_sec</K> (exit 124). <K>cancelled</K> - a
            human stopped it.</>,
            "A status the ledger cannot verify is never granted: the fallback is always the harsher one, because a run that lies about itself is worse than a run that failed.",
          ]} />
        ),
      },
      {
        id: "diagnose-ref", title: "Exit code cheat-sheet",
        body: (
          <UL items={[
            <><K>1</K> generic error · <K>2</K> bad arguments</>,
            <><K>124</K> TIMEOUT (killed by timeout_sec)</>,
            <><K>126</K> not executable · <K>127</K> command not found (PATH)</>,
            <><K>137</K> SIGKILL (often out-of-memory) · <K>143</K> SIGTERM</>,
          ]} />
        ),
      },
    ],
  },
]

export default function HelpPage() {
  usePageTitle("Help")
  const [active, setActive] = useState(SECTIONS[0].id)

  useEffect(() => {
    const obs = new IntersectionObserver(
      (entries) => {
        for (const e of entries)
          if (e.isIntersecting) setActive(e.target.id.replace("sec-", ""))
      },
      { rootMargin: "-10% 0px -85% 0px", threshold: 0 },
    )
    for (const s of SECTIONS) {
      const el = document.getElementById(`sec-${s.id}`)
      if (el) obs.observe(el)
    }
    return () => obs.disconnect()
  }, [])

  return (
    <div className="grid grid-cols-[220px_1fr] gap-8">
      {/* Sidebar */}
      <nav className="sticky top-20 h-fit space-y-1 text-sm">
        {SECTIONS.map((s) => (
          <div key={s.id}>
            <a
              href={`#sec-${s.id}`}
              className={`flex items-center gap-2 rounded-md px-2 py-1.5 transition-colors ${
                active === s.id
                  ? "bg-secondary font-medium"
                  : "text-muted-foreground hover:text-foreground"
              }`}
            >
              <s.icon className="size-3.5" /> {s.title}
            </a>
            {active === s.id && (
              <div className="ml-4 mt-0.5 space-y-0.5 border-l pl-3">
                {s.subs.map((sub) => (
                  <a key={sub.id} href={`#${sub.id}`} onClick={() => setActive(s.id)}
                    className="block py-0.5 text-xs text-muted-foreground hover:text-foreground">
                    {sub.title}
                  </a>
                ))}
              </div>
            )}
          </div>
        ))}
      </nav>

      {/* Content */}
      <div className="max-w-3xl space-y-12 pb-24">
        <div>
          <h1 className="text-2xl font-semibold">Documentation</h1>
          <p className="mt-1 text-sm text-muted-foreground">
            Everything the dashboard can do, in plain language. No prior knowledge required.
          </p>
        </div>
        {SECTIONS.map((s) => (
          <section key={s.id} id={`sec-${s.id}`} className="scroll-mt-20">
            <h2 className="mb-4 flex items-center gap-2 border-b pb-2 text-lg font-semibold">
              <s.icon className="size-5 text-muted-foreground" /> {s.title}
            </h2>
            <div className="space-y-8">
              {s.subs.map((sub) => (
                <div key={sub.id} id={sub.id} className="scroll-mt-20">
                  <h3 className="mb-2 text-sm font-semibold">{sub.title}</h3>
                  <div className="space-y-2">{sub.body}</div>
                  {sub.img && (
                    <div className="mt-3 aspect-[1400/860] overflow-hidden rounded-lg border shadow-sm">
                      <img src={uiAssetPath(sub.img)} alt={sub.title} className="h-full w-full object-cover" />
                    </div>
                  )}
                </div>
              ))}
            </div>
          </section>
        ))}
      </div>
    </div>
  )
}
