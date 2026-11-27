# Pizza Bot Inbox integration

Dashboard route: `/pizza`. Health API: `GET /api/pizza/status`.

## Architecture

Pizza Bot runs as a separate loopback sidecar because it owns a stateful DeepAgents/LangGraph
runtime, SQLite stores, HTTP/SSE protocol, skills, MCP connections and human approval state. The
Agent Dashboard owns navigation and sidecar health, then embeds the complete upstream web app in the
Pizza tab. This avoids copying or forking 72,000 lines of Pizza Bot UI/runtime into the dashboard.

```text
Agent Dashboard /pizza (standalone :7780, or KiroCrew /apps/agent-dashboard/api/ui/pizza)
  -> GET /api/pizza/status
  -> iframe /api/pizza/ui/  (same origin, relayed by the Dashboard backend)
Pizza Bot 127.0.0.1:7782
  -> Hono API + HTTP/SSE
  -> DeepAgents/LangGraph
  -> ~/.kiro/agents-state/pizza-bot
```

Both services bind only to `127.0.0.1`. The browser never receives the sidecar's address: the status
payload carries `ui_path` (`/api/pizza/ui/`), not a loopback URL.

## Same-origin proxy

`/api/pizza/ui/` and `/api/pizza/ui/{path}` relay to the one upstream `DASHBOARD_PIZZA_URL` names
(loopback HTTP only, no path or credentials). The browser chooses a path below it and nothing else:

- **Path.** Printable ASCII, no backslash, no NUL, no `.`/`..`/empty segment, no encoded `/`, `\` or
  NUL, and nothing still percent-encoded after one decode. Refused paths answer 400 and never reach
  the sidecar. Every policy below is decided on that once-decoded path, the form the sidecar routes
  on, so `%70izza-config.js` is `pizza-config.js`. The query string is relayed as-is; it cannot
  change the host.
- **Methods.** GET, HEAD, POST, PUT, PATCH and DELETE, bodies byte for byte. Writes still pass the
  outer request gate first: same-origin standalone, a signed owner-session request behind KiroCrew.
- **Credentials.** `Cookie`, `Authorization`, `Proxy-Authorization`, `Origin`, `Referer`,
  `Forwarded`, `X-Forwarded-*`, every `X-KiroCrew-*` and hop-by-hop header (plus any named in
  `Connection`) are dropped. When the sidecar runs with `PIZZA_API_TOKEN`, the backend reads it from
  the sidecar's loopback `/pizza-config.js` (4 KiB cap, only the exact
  `window.__PIZZA_CONFIG__ = {...};` assignment is parsed, cached 30 s) and adds
  `Authorization: Bearer` server-side. The token never reaches the browser, a log or an error: any
  relayed body, stream chunk or header that contains it fails closed with a 502. In a stream, bytes
  that could begin the token are held until the next chunk decides, so no part of it is ever sent.
- **Browser config.** `pizza-config.js` is synthesized: `apiBase` is the absolute proxied mount
  (`/api/pizza/ui` standalone, `/apps/agent-dashboard/api/pizza/ui` behind KiroCrew; the Pizza app
  resolves `apiBase` against the origin, so a relative `./` would point at the origin root) and
  there is no `apiToken`. Every spelling of that path is answered here and never relayed; writes to
  it answer 405.
- **Index.** Root-absolute `src`/`href` (`/pizza-config.js`, icons) are rewritten to `./`, and the
  inline theme script gets a per-response nonce, so the CSP keeps `script-src 'self' 'nonce-...'`
  without `'unsafe-inline'`.
- **Responses.** Redirects are never followed and answer 502 without `Location`. Only content
  headers are relayed (no `Set-Cookie`, CORS or the sidecar's own framing policy). Non-stream bodies
  are capped at 16 MiB, requests at 12 MiB (behind KiroCrew the gate already caps at 8 MiB).
  HTML, every XML type (`text/xml`, `application/xml`, any `*+xml`: RSS, XSLT, XHTML), SVG and
  JavaScript outside the app shell and its `assets/` are served as an `application/octet-stream`
  attachment with `CSP: sandbox`.
- **Streams.** `text/event-stream` responses (`/threads/events`, run streams) are relayed unbuffered
  with a 60 s idle bound; the sidecar heartbeats every 15 s, under the gateway's 60 s idle cut. Each
  stream has its own reader thread (never the shared worker pool), the browser is checked between
  chunks and every 0.5 s, and the upstream socket is shut down when the browser leaves, on error or
  on cancellation, so no upstream connection outlives its tab.
- **Timeouts.** 2 s connect, 30 s read for ordinary requests. A down sidecar answers 502 without its
  address.

Known gap, owned by Pizza Bot: its theme bridge accepts only the `localhost:7780` and
`127.0.0.1:7780` parent origins, so behind KiroCrew the embedded inbox keeps its own theme.

## Mail semantics

The inbox behaves like mail, not chat, because the agents behind it are long-running. Sending a
handoff files the conversation under an auto-created `Sent` folder and closes the pane; the reply
returns it to the inbox as unread, threaded like a mail conversation; replying re-files it under
`Sent` and the cycle repeats. A reply that needs the user's input lands in `Action Required`
instead, the `Waiting` filter counts what is still out, and the sidebar has a selection mode for
bulk delete. Messages addressed to the Pizza Bot itself remain a streaming chat.

## Bulk selection

Ticking one by one does not scale to an inbox of agent letters, so selection mode has two pickers:
by date (`Today`, `This week`, `This month`, `Before this month`, `All dates`) and by read state
(`Read`, `Unread`), combined and applied to the current filter or folder. Each date window is a union
of the list's own groups, so a preset's count adds up to the group headers on screen; groups that hold
picks are expanded so nothing about to be deleted sits folded away. Pinned conversations, letters
still waiting on a reply and runs in flight are never picked by a preset. Switching filter drops picks
the new view does not show, so a delete never reaches conversations you cannot see. The list asks the
sidecar for up to 2000 conversations instead of the default 200, otherwise the oldest letters, which
are exactly what a cleanup is after, would never load.

## Pane width

The conversation list is resizable, because 320px truncates almost every agent subject. The handle
between the list and the reading pane responds to drag, double-click (collapse and restore) and
arrow keys; the preference lives in `localStorage` under `pizza-sidebar-layout` and is re-clamped
against the current window, so it survives moving between a monitor and the laptop. It is a Pizza
Bot preference, not a Dashboard one: the `/pizza` tab only embeds the sidecar.

## Bridge for a fresh checkout

Upstream Pizza Bot has none of the endpoints agents publish through. The patch that adds them —
and everything above — ships in [`integrations/pizza-bot/`](../integrations/pizza-bot/), pinned to
the upstream base it applies to. A checkout without it renders an inbox nothing can reach.

## Runtime

- Source: a sibling Pizza Bot checkout, pinned by `integrations/pizza-bot/UPSTREAM`.
- Version tested: commit `2c5f0fd`, package version 1.0.0.
- Service: any user-level service manager that keeps the sidecar bound to loopback.
- URL: `http://127.0.0.1:7782`.
- Data: a local state directory outside the source checkout.
- Provider and model: configured in Pizza Bot, not hardcoded by the Dashboard integration.

## Security

- Loopback only. Never bind to `0.0.0.0`.
- No default filesystem grant. Add individual roots read-only unless a workflow requires writes.
- Do not place bearer tokens in URLs. The Dashboard proxy injects the sidecar bearer server-side.
- MCP servers and plugins execute as the local user and require review before installation.
- Routine thread content and customer data stay out of Dashboard logs.

## Notification direction

After the inbox is proven stable, agents publish routine completion, report and needs-input events to
Pizza Bot. macOS Reminders remain only for critical findings and one deduplicated escalation when
Action/Unread has not been checked for the agreed threshold. Migration must use a single notification
adapter, not edits duplicated across every agent.

## Theme integration

The Dashboard observes its root `dark` class and sends `light` or `dark` to the embedded Pizza app.
Pizza validates the parent origin, applies the same theme and reasserts it if its stored preference
tries to override the Dashboard. Both modes were verified from the rendered iframe DOM and screenshots.

## Direct agent bridge pilot

The Pizza Composer has a `To` field with `Pizza Bot` plus exact Kiro agent names. A Kiro target uses
the durable A2A queue and returns the semantic result to the same Pizza thread. The return watcher
runs every 15 seconds and deduplicates by handoff ID. `NEEDS_INPUT` responses become unread and move
to the `Action Required` folder. Native Pizza `Action` remains reserved for genuine LangGraph HITL.

The integration was validated with simple results, long-running analysis, review flows, pending
responses and response redelivery. Attachments remain disabled for Kiro recipients until the
pointer and classification contract is defined.
