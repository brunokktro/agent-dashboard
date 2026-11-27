/** backend - where this SPA is mounted, and how to reach its API from there.
 *
 * The same bundle runs in two places:
 *
 *  * standalone: served at `/` by its own backend; the API is `/api`, and the
 *    router has no basename. It may also be opened at `/api/ui/` directly.
 *  * behind KiroCrew: framed at `/apps/<name>/api/ui/`, because the gateway
 *    proxies only `/apps/<name>/api/<path>` to the backend's `/api/<path>`.
 *    The API is then `/apps/<name>/api`, and the gateway speaks HTTP and SSE
 *    but not WebSocket.
 *
 * Every request the SPA makes goes through `backendPath`, so no page carries a
 * prefix of its own and adding a page cannot forget one.
 */

export interface Mount {
  /** Prefix that replaces `/api` in every backend URL. */
  apiRoot: string
  /** React Router basename: where client-side routes start. */
  basename: string
  /** Behind the KiroCrew HTTP proxy: no WebSocket, so no live events or terminals. */
  proxied: boolean
}

const UI_MOUNT = /^((?:\/apps\/[a-z0-9][a-z0-9-]*)?\/api)\/ui(?:\/|$)/  // app names: manifest [a-z0-9-]

/** The mount a page at `pathname` lives under. Pure, so it is testable without a DOM. */
export function mountFromPath(pathname: string): Mount {
  const m = UI_MOUNT.exec(pathname)
  if (!m) return { apiRoot: "/api", basename: "", proxied: false }
  return { apiRoot: m[1], basename: `${m[1]}/ui`, proxied: m[1] !== "/api" }
}

let cached: Mount | null = null

/** The mount of the running page, decided once at boot. */
export function currentMount(): Mount {
  if (cached === null) {
    const pathname = (globalThis as { location?: { pathname?: string } }).location?.pathname ?? "/"
    cached = mountFromPath(pathname)
  }
  return cached
}

/** `/api/...` rewritten for `mount`. Anything else is a programming error. */
export function backendPathFor(mount: Mount, path: string): string {
  if (path !== "/api" && !path.startsWith("/api/") && !path.startsWith("/api?"))
    throw new Error(`backendPath expects an /api path, got ${path}`)
  return mount.apiRoot + path.slice("/api".length)
}

/** `/api/...` for the running page. */
export function backendPath(path: string): string {
  return backendPathFor(currentMount(), path)
}

/** A file the SPA bundle ships (e.g. `/help/x.png`), for the running page. */
export function uiAssetPath(path: string): string {
  if (!path.startsWith("/")) throw new Error(`uiAssetPath expects an absolute path, got ${path}`)
  return currentMount().basename + path
}

/** WebSocket endpoints exist only when the page talks to its backend directly. */
export function liveSocketsAvailable(): boolean {
  return !currentMount().proxied
}

/** Shown wherever a WebSocket feature is switched off behind the proxy. */
export const PROXIED_SOCKETS_MESSAGE =
  "Opened through KiroCrew, which proxies HTTP and SSE but not WebSocket. " +
  "Terminals and live push events are off here; data still refreshes by polling. " +
  "Open the dashboard standalone (outside KiroCrew) to use terminals."
