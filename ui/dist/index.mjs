import { jsxs as d, Fragment as c, jsx as n } from "react/jsx-runtime";
import { useAppApi as p } from "@kirocrew/app-sdk";
import { PageHeader as h, Card as f, CardTitle as b } from "@kirocrew/app-sdk/ui";
import { useState as u, useEffect as m } from "react";
const g = "/apps/agent-dashboard/api/ui/";
function w(r) {
  return !!(r && r.getElementById("root"));
}
const y = (r) => new Promise((a) => setTimeout(a, r));
async function x(r, { attempts: a = 30, delayMs: i = 500, wait: s = y } = {}) {
  if (a < 1) throw new Error("attempts must be at least 1");
  let o;
  for (let t = 1; t <= a; t += 1)
    try {
      const e = await r();
      if (e.status !== "ok" || !Number.isInteger(e.port) || e.port < 1 || e.port > 65535)
        throw new Error("app host returned an invalid status or port");
      return e;
    } catch (e) {
      o = e, t < a && await s(i);
    }
  const l = o instanceof Error ? o.message : String(o);
  throw new Error(`backend did not become reachable after ${a} attempts: ${l}`);
}
function C() {
  const r = p(), [a, i] = u(!1), [s, o] = u(null);
  m(() => {
    let t = !1;
    return o(null), x(() => r.get("/apps/agent-dashboard/api/apphost")).then(() => {
      t || i(!0);
    }).catch((e) => {
      t || o(e.message);
    }), () => {
      t = !0;
    };
  }, []);
  const l = (t) => {
    let e = null;
    try {
      e = t.currentTarget.contentDocument;
    } catch {
      return;
    }
    w(e) || o("the dashboard page did not load through the KiroCrew proxy (the backend answered with an error)");
  };
  return s ? /* @__PURE__ */ d(c, { children: [
    /* @__PURE__ */ n(h, { title: "Agent Dashboard", subtitle: "Local-first observability for your agent fleet" }),
    /* @__PURE__ */ n("div", { className: "px-6 pb-8", children: /* @__PURE__ */ d(f, { children: [
      /* @__PURE__ */ n(b, { children: "Backend not reachable" }),
      /* @__PURE__ */ d("p", { className: "text-sm text-muted", children: [
        "The dashboard backend did not answer: ",
        s
      ] }),
      /* @__PURE__ */ n("p", { className: "text-sm text-muted", children: "If this is the first start, the frontend may still be building (onEnable builds both bundles once). Check the app logs, then reload this page." })
    ] }) })
  ] }) : a ? /* @__PURE__ */ n(
    "iframe",
    {
      src: g,
      title: "Agent Dashboard",
      onLoad: l,
      className: "h-full w-full flex-1 border-0",
      style: { minHeight: 0 }
    }
  ) : /* @__PURE__ */ n(c, { children: /* @__PURE__ */ n(h, { title: "Agent Dashboard", subtitle: "Connecting to the dashboard backend..." }) });
}
export {
  C as default
};
