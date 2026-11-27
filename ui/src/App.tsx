import { useAppApi } from '@kirocrew/app-sdk'
import { Card, CardTitle, PageHeader } from '@kirocrew/app-sdk/ui'
import { DASHBOARD_UI_PATH, isDashboardDocument, resolveAppHost } from './appHost'
import { useEffect, useState, type SyntheticEvent } from 'react'

/**
 * Thin shell wrapper (format A): the real dashboard is the SPA served by the
 * app's own FastAPI backend, framed SAME-ORIGIN through the KiroCrew HTTP proxy
 * at /apps/agent-dashboard/api/ui/. That works locally and remotely, because
 * the browser only ever talks to the gateway. The proxy is HTTP and SSE only,
 * so the SPA turns terminals and live push events off when it sees this mount.
 *
 * Before framing, the wrapper waits (bounded) for the proxied /api/apphost
 * health answer, so a backend still starting or failing shows an actionable
 * card instead of a frame with a gateway error in it.
 */
export default function AgentDashboard() {
  const api = useAppApi()
  const [ready, setReady] = useState(false)
  const [error, setError] = useState<string | null>(null)

  useEffect(() => {
    let cancelled = false
    setError(null)

    // KiroCrew may mount this wrapper before an updated backend is up. Retry that
    // expected startup race, but fail visibly after the bounded window.
    resolveAppHost(() => api.get('/apps/agent-dashboard/api/apphost'))
      .then(() => {
        if (!cancelled) setReady(true)
      })
      .catch((e: Error) => {
        if (!cancelled) setError(e.message)
      })

    return () => { cancelled = true }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  const onFrameLoad = (event: SyntheticEvent<HTMLIFrameElement>) => {
    // Same origin, so the frame's document is readable: a gateway 502 or a
    // missing build lands here as a page without the SPA's root element.
    let doc: Document | null = null
    try { doc = event.currentTarget.contentDocument } catch { /* cross-origin: leave it */ return }
    if (!isDashboardDocument(doc))
      setError('the dashboard page did not load through the KiroCrew proxy (the backend answered with an error)')
  }

  if (error) {
    return (
      <>
        <PageHeader title="Agent Dashboard" subtitle="Local-first observability for your agent fleet" />
        <div className="px-6 pb-8">
          <Card>
            <CardTitle>Backend not reachable</CardTitle>
            <p className="text-sm text-muted">
              The dashboard backend did not answer: {error}
            </p>
            <p className="text-sm text-muted">
              If this is the first start, the frontend may still be building
              (onEnable builds both bundles once). Check the app logs, then reload this page.
            </p>
          </Card>
        </div>
      </>
    )
  }

  if (!ready) {
    return (
      <>
        <PageHeader title="Agent Dashboard" subtitle="Connecting to the dashboard backend..." />
      </>
    )
  }

  return (
    <iframe
      src={DASHBOARD_UI_PATH}
      title="Agent Dashboard"
      onLoad={onFrameLoad}
      className="h-full w-full flex-1 border-0"
      style={{ minHeight: 0 }}
    />
  )
}
