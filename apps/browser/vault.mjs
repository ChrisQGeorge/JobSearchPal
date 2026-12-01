// Vault helper for the auto-apply browser.
//
// The agent never sees stored passwords / TOTP codes. When it needs one it
// focuses the field (via Playwright MCP) and asks the JobSearchPal API,
// which decrypts the secret and posts it here; we type it into whatever
// element currently has focus — but only if that element's page/frame is
// on the credential's own domain, so a look-alike page can't harvest it.
//
//   GET  /health   → { ok, connected, tabs: [{ url, title }] }
//   POST /type     → { text, domain } — insert text into the focused field
//   POST /reset    → close extra tabs, leave one on about:blank
//   POST /record/start, /record/stop → record what the USER does while the
//                  agent waits for them (stop returns the events)
//
// Internal docker network only; every request carries x-browser-key.

import http from "node:http";
import { chromium } from "playwright-core";

const KEY = process.env.BROWSER_KEY || "";
const CDP = "http://127.0.0.1:9222";
const PORT = 8932;

let browserPromise = null;

async function browser() {
  if (browserPromise) {
    const b = await browserPromise.catch(() => null);
    if (b && b.isConnected()) return b;
  }
  browserPromise = chromium.connectOverCDP(CDP, { timeout: 15000 });
  return browserPromise;
}

async function pages() {
  const b = await browser();
  return b.contexts().flatMap((c) => c.pages());
}

function hostOf(url) {
  try {
    return new URL(url).hostname.toLowerCase();
  } catch {
    return "";
  }
}

function onDomain(host, domain) {
  const d = String(domain || "").toLowerCase().replace(/^\.+/, "");
  return Boolean(d) && (host === d || host.endsWith("." + d));
}

// The frame (any page, any depth) whose document has focus on an editable
// element. Most recently opened pages are checked first.
async function focusedFrame() {
  for (const page of (await pages()).reverse()) {
    for (const frame of page.frames()) {
      try {
        const ok = await frame.evaluate(() => {
          const e = document.activeElement;
          if (!e || !document.hasFocus()) return false;
          const tag = e.tagName;
          return tag === "INPUT" || tag === "TEXTAREA" || e.isContentEditable;
        });
        if (ok) return { page, frame };
      } catch {
        /* detached / cross-process frame — skip */
      }
    }
  }
  return null;
}

// ---- Recording the user's intervention -------------------------------------
// While the agent waits for the user (stuck page, CAPTCHA, odd widget), we
// record what the user does in the browser so the agent can continue from
// it and the site's skill can be written from it. Recorded: navigations,
// clicks (element role/text/label), dropdown / checkbox / radio choices,
// file pickers and form submits. NEVER recorded: what is typed into text
// fields — only that a field was filled.
const RECORDER = `(() => {
  if (window.__jspRecorderInstalled) return;
  window.__jspRecorderInstalled = true;
  const txt = (s) => String(s || "").replace(/\\s+/g, " ").trim().slice(0, 80);
  const labelOf = (el) => {
    if (!el || !el.getAttribute) return "";
    const aria = el.getAttribute("aria-label");
    if (aria) return txt(aria);
    if (el.labels && el.labels[0]) return txt(el.labels[0].innerText);
    const by = el.getAttribute("aria-labelledby");
    if (by) {
      const ref = document.getElementById(by.split(" ")[0]);
      if (ref) return txt(ref.innerText);
    }
    return txt(el.getAttribute("placeholder") || el.getAttribute("title") || el.getAttribute("name") || "");
  };
  const describe = (el) => ({
    tag: el.tagName ? el.tagName.toLowerCase() : "",
    role: (el.getAttribute && el.getAttribute("role")) || undefined,
    type: (el.getAttribute && el.getAttribute("type")) || undefined,
    text: ["input", "textarea", "select"].includes((el.tagName || "").toLowerCase()) ? undefined : txt(el.innerText),
    label: labelOf(el) || undefined,
    id: el.id || undefined,
  });
  const send = (ev) => { try { window.__jspRecord && window.__jspRecord(ev); } catch (e) {} };
  document.addEventListener("click", (e) => {
    const el = (e.target.closest && e.target.closest("a,button,[role=button],[role=option],[role=tab],[role=menuitem],[role=checkbox],[role=radio],[role=combobox],label,summary,input,select")) || e.target;
    send({ type: "click", el: describe(el) });
  }, true);
  document.addEventListener("change", (e) => {
    const el = e.target;
    if (!el || !el.tagName) return;
    const d = describe(el);
    const t = String(el.type || "").toLowerCase();
    if (el.tagName === "SELECT") d.chosen = txt(el.options[el.selectedIndex] && el.options[el.selectedIndex].text);
    else if (t === "checkbox" || t === "radio") d.checked = !!el.checked;
    else if (t === "file") d.files = el.files ? el.files.length : 0;
    else d.filled = !!el.value;
    send({ type: "change", el: d });
  }, true);
  document.addEventListener("submit", (e) => send({ type: "submit", el: describe(e.target) }), true);
})();`;

let recording = null; // { events: [] } while active
const preparedContexts = new WeakSet();

function record(ev) {
  if (!recording) return;
  const last = recording.events[recording.events.length - 1];
  const key = JSON.stringify(ev);
  if (last && JSON.stringify(last) === key) return;
  if (recording.events.length < 500) recording.events.push({ ...ev, t: Date.now() });
}

async function prepareRecording() {
  const b = await browser();
  for (const ctx of b.contexts()) {
    if (!preparedContexts.has(ctx)) {
      preparedContexts.add(ctx);
      await ctx
        .exposeBinding("__jspRecord", (source, ev) => record({ ...ev, url: source.frame.url() }))
        .catch((e) => console.log("exposeBinding:", String(e).slice(0, 200)));
      await ctx.addInitScript(RECORDER).catch(() => {});
      const hook = (p) =>
        p.on("framenavigated", (f) => {
          if (f === p.mainFrame()) record({ type: "navigate", url: f.url() });
        });
      ctx.pages().forEach(hook);
      ctx.on("page", hook);
    }
    // Pages already open don't get init scripts — install it now.
    for (const p of ctx.pages()) for (const f of p.frames()) await f.evaluate(RECORDER).catch(() => {});
  }
}

function send(res, status, body) {
  res.writeHead(status, { "content-type": "application/json" });
  res.end(JSON.stringify(body));
}

async function readJson(req) {
  let raw = "";
  for await (const chunk of req) {
    raw += chunk;
    if (raw.length > 64 * 1024) throw new Error("body too large");
  }
  return raw ? JSON.parse(raw) : {};
}

const server = http.createServer(async (req, res) => {
  // One line per request in `docker logs jsp-browser` — never the body
  // (it can carry a secret being typed).
  const t0 = Date.now();
  res.on("finish", () =>
    console.log(`${new Date().toISOString()} ${req.method} ${req.url} → ${res.statusCode} (${Date.now() - t0} ms)`),
  );
  if (KEY && req.headers["x-browser-key"] !== KEY) return send(res, 401, { error: "unauthorized" });
  try {
    if (req.method === "GET" && req.url === "/health") {
      try {
        const ps = await pages();
        const tabs = await Promise.all(
          ps.map(async (p) => ({ url: p.url(), title: await p.title().catch(() => "") })),
        );
        return send(res, 200, { ok: true, connected: true, tabs });
      } catch (e) {
        return send(res, 200, { ok: true, connected: false, error: String(e).slice(0, 300) });
      }
    }
    if (req.method === "POST" && req.url === "/type") {
      const { text, domain } = await readJson(req);
      if (typeof text !== "string" || !text) return send(res, 400, { error: "text required" });
      const hit = await focusedFrame();
      if (!hit) {
        return send(res, 409, {
          error: "No input field has focus. Click the field first (browser_click), then ask again.",
        });
      }
      const url = hit.frame.url();
      const host = hostOf(url);
      if (!onDomain(host, domain)) {
        console.log(`type refused: focused field on ${host}, credential for ${domain}`);
        // Never type a secret into a page that isn't the credential's site.
        return send(res, 409, {
          error: `The focused field is on ${host || "an unknown page"}, not ${domain} — refusing to type this credential there.`,
          host,
        });
      }
      await hit.page.keyboard.insertText(text);
      return send(res, 200, { ok: true, host });
    }
    if (req.method === "POST" && req.url === "/record/start") {
      await prepareRecording();
      recording = { events: [] };
      const ps = await pages();
      return send(res, 200, { ok: true, url: ps.length ? ps[ps.length - 1].url() : null });
    }
    if (req.method === "POST" && req.url === "/record/stop") {
      const events = recording ? recording.events : [];
      recording = null;
      return send(res, 200, { ok: true, events });
    }
    if (req.method === "POST" && req.url === "/reset") {
      const ps = await pages();
      for (const p of ps.slice(1)) await p.close().catch(() => {});
      if (ps[0]) await ps[0].goto("about:blank").catch(() => {});
      return send(res, 200, { ok: true });
    }
    return send(res, 404, { error: "not found" });
  } catch (e) {
    return send(res, 500, { error: String(e).slice(0, 500) });
  }
});

server.listen(PORT, "0.0.0.0", () => console.log(`vault helper on :${PORT}`));
