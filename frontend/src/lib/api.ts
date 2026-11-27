/** Typed client for the dashboard backend API. */
import { backendPath } from "@/lib/backend"

export interface RunRow {
  id: number
  job_id: string
  started_at: string | null
  duration_sec: number | null
  status: string
  exit_code: number | null
  log_path: string | null
}

export interface AgentStats {
  total: number
  ok: number
  fail: number
  avg_dur: number
  last: RunRow | null
  trend: "up" | "down" | "flat" | "none"
  score: number
  recent: RunRow[]
}

export interface AgentSummary {
  name: string
  has_config?: boolean
  cli_name?: string
  description: string
  stats: AgentStats
  is_running: boolean
  job: { id: string; cron: string } | null
}

export interface Alert {
  type: "info" | "warn" | "fail"
  message: string
  items?: { id: number; job_id: string; started_at: string; exit_code: number | null; duration_sec?: number | null; log_path?: string | null }[]
  ids?: string
}

export interface ScheduleJob {
  id: string
  cron: string
  timeout_sec?: number
  enabled: boolean
  description?: string
  last_run: { started_at: string; status: string } | null
  is_running?: boolean
}

/** Which Run actions the observed ecosystem can perform: triggering delegates
 *  to the ecosystem's runners (run-agent.sh/.py, run-scheduled.sh/.py; Windows
 *  runs only the .py), which the ecosystem owns, not this app. */
export interface Capabilities {
  run_agent: boolean
  run_job: boolean
}

/** Why a Run button is disabled - shown as its tooltip. */
export const RUNNER_HINT =
  "Disabled: this ecosystem has no runner script. Run " +
  "`bin/init-ecosystem --runners` to scaffold scripts/run-agent.sh/.py and " +
  "run-scheduled.sh/.py in your DASHBOARD_AGENTS_DIR (it never overwrites an " +
  "existing file; Windows runs only the .py) - see 'Runner scripts' in the README."

export interface Overview {
  agents: AgentSummary[]
  metrics: { total_runs: number; ok_24h: number; fail_24h: number; running: string[] }
  alerts: Alert[]
  timeline: RunRow[]
  schedule: ScheduleJob[]
  chart: { day: string; date: string; ok: number; fail: number }[]
  capabilities: Capabilities
}

export interface AgentDetail {
  info: {
    name: string
    cli_name?: string
    description: string
    md_lines: number
    has_json: boolean
    data_files: number
    deps: string
  }
  stats: AgentStats
  runs: RunRow[]
  job: { id: string; cron: string; timeout_sec: number } | null
  capabilities: Capabilities
}

export interface QueueItem {
  id: string
  agent: string
  input: string
  priority: string
  status: string
  created: string
  result?: string
  completedAt?: string
}

export interface QueueData {
  counts: { pending: number; running: number; done: number; failed: number }
  stuck: string[]
  items: QueueItem[]
}

export interface HealthAgent {
  name: string
  score: number
  total: number
  ok: number
  fail: number
  avg_dur: number
  trend: string
  last_run: string | null
}

export interface SupervisorData {
  status: string
  pid: string | null
  uptime: string | null
  today_runs: number
  total_runs: number
  schedule: (ScheduleJob & { script?: string })[]
  capabilities: Capabilities
}

export interface LogFile {
  name: string
  size_kb: number
  mtime: string
}

/** ── A2A (inter-agent protocol) ──────────────────────────────────────
 *  Mirrors the payload of GET /api/a2a. Every field is produced by the
 *  ecosystem's canonical readers (read-handoffs.py / read-discoveries.py) -
 *  notably `status: "stale"`, which is DERIVED from timeout_sec upstream and
 *  never stored on disk. */
export type HandoffStatus =
  | "pending" | "running" | "done" | "failed" | "deferred" | "canceled" | "stale" | "unknown"

export interface Handoff {
  id: string
  ts: string
  from: string | null
  to: string | null
  skill: string | null
  status: HandoffStatus
  result: string | null
  expected_output: string | null
  acceptance_pattern: string | null
  timeout_sec: number | null
  trace_id: string | null
  has_input: boolean
  input_keys: string[]
}

export interface Discovery {
  ts: string
  from: string | null
  topic: string | null
  to: string[]
  broadcast: boolean
  ttl_days: number
  content: string
  truncated: boolean
  content_chars: number
}

export interface Watermark {
  consumer: string
  watermark: string | null
  never_acked: boolean
  lag: number
  lag_capped: boolean
}

/** A disagreement between the audit log and the real delivery queue. */
export interface Drift {
  id: string
  kind: "orphan_audit" | "untracked_queue"
  status: string
  to: string | null
  detail: string
}

export interface A2AData {
  available: boolean
  degraded: string[]
  sources: {
    handoffs: string
    discoveries: string
    watermarks: string
    queue: string
    parsers: Record<string, string>
    handoffs_exists: boolean
    discoveries_exists: boolean
  }
  queue: {
    counts: Record<string, number>
    queue_totals: Record<string, number>
    capped: string[]
  }
  handoffs: { counts: Record<string, number>; total: number; items: Handoff[]; shown: number }
  discoveries: { total: number; newest_ts: string | null; since_hours: number; items: Discovery[] }
  watermarks: Watermark[]
  worker: {
    healthy: boolean
    last_cycle_at: string | null
    last_cycle_started: number | null
    last_error_at: string | null
    last_error: string | null
  }
  drift: Drift[]
}

export interface PizzaStatus {
  available: boolean
  healthy: boolean
  compatible: boolean
  detail: string | null
  service: string | null
  protocol_version: number | null
  api_version: string | null
  /** Same-origin proxy path of the Pizza UI; the sidecar's loopback URL is never exposed. */
  ui_path: string
}

async function get<T>(path: string): Promise<T> {
  const r = await fetch(backendPath(path))
  if (!r.ok) throw new Error(`${path}: HTTP ${r.status}`)
  return r.json()
}

async function post<T>(path: string, body?: unknown): Promise<T> {
  const r = await fetch(backendPath(path), {
    method: "POST",
    headers: body !== undefined ? { "Content-Type": "application/json" } : undefined,
    body: body !== undefined ? JSON.stringify(body) : undefined,
  })
  if (!r.ok) throw new Error(`${path}: HTTP ${r.status}`)
  return r.json()
}

export const api = {
  overview: () => get<Overview>("/api/overview"),
  agent: (name: string) => get<AgentDetail>(`/api/agent/${name}`),
  queue: () => get<QueueData>("/api/queue"),
  health: () => get<{ agents: HealthAgent[] }>("/api/health"),
  supervisor: () => get<SupervisorData>("/api/supervisor"),
  logs: () => get<{ files: LogFile[] }>("/api/logs"),
  a2a: () => get<A2AData>("/api/a2a"),
  pizza: () => get<PizzaStatus>("/api/pizza/status"),

  triggerJob: (jobId: string) => post<{ ok: boolean; agent: string }>(`/api/trigger/${jobId}`),
  triggerAgent: (name: string) => post<{ ok: boolean; log: string }>(`/api/trigger-agent/${name}`),
  ackAlerts: (ids: string[]) => post<{ ok: boolean }>("/api/alerts/ack", { ids }),
  queueRetry: (id: string) => post<{ ok: boolean }>(`/api/queue/retry/${id}`),
  queueCancel: (id: string) => post<{ ok: boolean }>(`/api/queue/cancel/${id}`),
  enqueue: (agent: string, input: string, priority = "medium") =>
    post<{ ok: boolean; id: string }>("/api/queue/enqueue", { agent, input, priority }),
}

/** "2026-08-06 12:00:00" -> "3h ago" */
export function relativeTime(iso: string | null | undefined): string {
  if (!iso) return "—"
  const then = new Date(iso.replace(" ", "T")).getTime()
  if (Number.isNaN(then)) return iso
  const s = Math.max(0, Math.floor((Date.now() - then) / 1000))
  if (s < 60) return `${s}s ago`
  if (s < 3600) return `${Math.floor(s / 60)}m ago`
  if (s < 86400) return `${Math.floor(s / 3600)}h ago`
  return `${Math.floor(s / 86400)}d ago`
}

export function fmtDuration(sec: number | null | undefined): string {
  if (sec == null) return "—"
  if (sec < 60) return `${sec}s`
  if (sec < 3600) return `${Math.floor(sec / 60)}m${sec % 60 ? ` ${sec % 60}s` : ""}`
  return `${Math.floor(sec / 3600)}h ${Math.floor((sec % 3600) / 60)}m`
}
