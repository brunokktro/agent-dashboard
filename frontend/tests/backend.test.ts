/** Unit tests for lib/backend: one mount decision for API calls, router and sockets.
 *
 * The router test renders the REAL react-router StaticRouter with the basename
 * this module derives, so "deep links work behind the proxy" is measured on the
 * library that does the stripping, not on a copy of its rules.
 */
import { test } from "node:test"
import assert from "node:assert/strict"
import { createElement as h } from "react"
import { renderToString } from "react-dom/server"
import { Route, Routes, useParams } from "react-router-dom"
import { StaticRouter } from "react-router"

import { backendPathFor, mountFromPath } from "../src/lib/backend.ts"

const STANDALONE = { apiRoot: "/api", basename: "", proxied: false }
const PROXIED = {
  apiRoot: "/apps/agent-dashboard/api",
  basename: "/apps/agent-dashboard/api/ui",
  proxied: true,
}

test("standalone pages keep /api and no basename", () => {
  for (const p of ["/", "/agents", "/agent/alpha", "/logs", "/agent/api", "/apix/ui/"])
    assert.deepEqual(mountFromPath(p), STANDALONE, p)
})

test("pages under the KiroCrew proxy use the gateway prefix", () => {
  for (const p of [
    "/apps/agent-dashboard/api/ui/",
    "/apps/agent-dashboard/api/ui",
    "/apps/agent-dashboard/api/ui/agent/alpha",
    "/apps/agent-dashboard/api/ui/logs",
  ]) assert.deepEqual(mountFromPath(p), PROXIED, p)
})

test("the /api/ui mount opened directly stays standalone (sockets on)", () => {
  assert.deepEqual(mountFromPath("/api/ui/agent/x"),
    { apiRoot: "/api", basename: "/api/ui", proxied: false })
})

test("look-alike paths are not a mount", () => {
  for (const p of ["/apps/a/b/api/ui/", "/apps/../api/ui/", "/x/api/ui/", "/apps/agent-dashboard/api/uix"])
    assert.deepEqual(mountFromPath(p), STANDALONE, p)
})

test("backendPath rewrites /api once, query included", () => {
  assert.equal(backendPathFor(STANDALONE, "/api/overview"), "/api/overview")
  assert.equal(backendPathFor(PROXIED, "/api/overview"), "/apps/agent-dashboard/api/overview")
  assert.equal(backendPathFor(PROXIED, "/api/version?check=1"),
    "/apps/agent-dashboard/api/version?check=1")
  assert.equal(backendPathFor(PROXIED, "/api/logs/stream/a.log"),
    "/apps/agent-dashboard/api/logs/stream/a.log")
  assert.equal(backendPathFor(PROXIED, "/api/pizza/ui/"), "/apps/agent-dashboard/api/pizza/ui/")
})

test("backendPath refuses anything that is not an /api path", () => {
  for (const p of ["/logs/stream/a.log", "http://127.0.0.1:7782/", "//evil/api", "/apix", "api/x"])
    assert.throws(() => backendPathFor(PROXIED, p), /expects an \/api path/, p)
})

function AgentName() {
  return h("span", null, `agent=${useParams().name}`)
}

function render(basename: string, location: string): string {
  return renderToString(
    h(StaticRouter, { basename: basename || undefined, location },
      h(Routes, null,
        h(Route, { path: "/", element: h("span", null, "overview") }),
        h(Route, { path: "/agent/:name", element: h(AgentName) }),
        h(Route, { path: "*", element: h("span", null, "not-found") }))))
}

test("router basename resolves deep links standalone and proxied", () => {
  for (const [path, want] of [
    ["/", "overview"],
    ["/agent/alpha", "agent=alpha"],
    ["/apps/agent-dashboard/api/ui/", "overview"],
    ["/apps/agent-dashboard/api/ui/agent/alpha", "agent=alpha"],
    ["/api/ui/agent/beta", "agent=beta"],
  ] as const) {
    assert.match(render(mountFromPath(path).basename, path), new RegExp(want), path)
  }
  // control: the proxied URL WITHOUT the derived basename is not the agent page
  assert.match(render("", "/apps/agent-dashboard/api/ui/agent/alpha"), /not-found/)
})
